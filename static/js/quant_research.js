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
  async function loadV1104Extended() {
    const box = byId("v1104ResearchCard");
    if (!box) return;
    try {
      const [sumRes, lbRes, mpRes] = await Promise.all([
        fetch("/api/quant-research/v1104-summary").then(r => r.ok ? r.json() : null),
        fetch("/api/models/leaderboard").then(r => r.ok ? r.json() : null),
        fetch("/api/quant-research/minute-protocol").then(r => r.ok ? r.json() : null),
      ]);
      if (!sumRes || (!sumRes.v11041 && !sumRes.v1104)) {
        box.innerHTML = "<p class='muted'>尚未生成 v1.10.4.1 扩展无泄漏复核报告。</p>";
        return;
      }
      const d41 = sumRes.v11041;
      const d4 = sumRes.v1104;
      const pm = (d41 || d4).panel_meta || {};
      const histRows = (sumRes.history_comparison || []).map(h => [
        h.version, h.label, count(h.symbols), count(h.rows), h.test_window, h.leak_free ? "是（Purge+Embargo）" : "历史旧口径（已归档）",
      ]);

      const calRows = d41 ? ["T+1_open", "T+1_close", "T+2_close", "T+3_close"].map(h => {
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
      const execRows = (d41?.executable_v1_study?.exit_rules_by_sizing?.["100_shares"] || d4?.v1_5d_low_ablation_and_rebound?.executable_exit_rules_2026 || []).map(x => [
        x.rule, count(x.filled_trades ?? x.trades), `${decimal(x.mean_net_pct, 2)}%`, percent(x.win_rate),
        decimal(x.payoff_ratio, 2), `${decimal(x.p10_net_pct, 2)}% ~ ${decimal(x.p90_net_pct, 2)}%`,
        x.same_bar_unknown != null ? `${count(x.same_bar_unknown)} / 锁仓${count(x.limit_down_carry_events)}` : "—",
      ]);

      const bundle = lbRes?.bundle || {};
      const dep = lbRes?.dependency_check || {};
      const excl = lbRes?.excluded_counts || {};
      const cov = lbRes?.coverage_summary || {};
      const coh = lbRes?.cohorts_summary || {};
      const c27 = coh.forward_2027 || {};
      const c26 = coh.historical_2026 || {};
      const cohortLine = `<p class="muted" style="font-size:12px"><b>分组隔离统计</b>：2027正式前向研究（冻结 ${count(c27.frozen_n)} · 已核验 ${count(c27.verified_n)} · ${count(c27.distinct_days)}交易日 · 待重试 ${count(c27.missing_retry_n)} · 排除 ${count(c27.excluded_n)}）｜ 2026历史复核（冻结 ${count(c26.frozen_n)} · 已核验 ${count(c26.verified_n)} · ${count(c26.distinct_days)}交易日 · 排除 ${count(c26.excluded_n)}）。</p>`;
      const covLine = `<p class="muted" style="font-size:12px"><b>同窗覆盖明细</b>：应生成事件 ${count(cov.expected_events)} · 成功冻结 ${count(cov.frozen_events)} · 缺数据/缺模型/写库失败 ${count(cov.failed_missing_data)}/${count(cov.failed_missing_model)}/${count(cov.failed_write_error)} · 已到期可核验 ${count(cov.matured_verifiable)} · 成功核验 ${count(cov.verified_success)} · 停牌/暂缺失 ${count(cov.suspended_count)}/${count(cov.missing_data_retry_count)} · 迟到及补算排除 ${count(cov.excluded_late_or_backfill)}。</p>`;
      const exclTxt = Object.keys(excl).length
        ? ` · 已排除非正式前向记录：${Object.entries(excl).map(([k, v]) => `${k}=${v}`).join(" / ")}`
        : "";
      const modelStatusRows = Object.entries(bundle.per_model_status || {}).map(([k, v]) => [
        k, v.active ? "已激活" : "未激活/降级", v.status || "--", v.reason || "--",
      ]);
      const liveRows = (lbRes?.rows || []).map(r => [
        `${r.horizon} · ${r.model_name}`,
        r.feature_mode || "--",
        `${count(r.total_frozen)} (${r.prediction_coverage_pct != null ? decimal(r.prediction_coverage_pct, 1) + "%" : "—"})`,
        `${count(r.verified_n)} (${count(r.paired_days)}交易日)`,
        r.mae != null ? `${decimal(r.mae, 4)} / ${r.rmse != null ? decimal(r.rmse, 4) : "—"}` : "待到期",
        r.skill != null ? percent(r.skill) : "待核",
        r.cov80 != null ? `${percent(r.cov80)} (宽${decimal(r.mean_width80, 2)} · 固${r.fixed_cov80 != null ? percent(r.fixed_cov80) : "—"})` : "—",
        r.lifecycle || "insufficient_days",
      ]);
      const mkTbl = (head, rows) => {
        const ths = head.map(h => `<th>${h}</th>`).join("");
        const trs = rows.map(r => `<tr>${r.map((v, i) => i === 0 ? `<th>${v}</th>` : `<td>${v}</td>`).join("")}</tr>`).join("");
        return `<div class="table-wrap"><table><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`;
      };
      const msBanner = ms ? `<p class="muted" style="font-size:12px"><b>同日配对显著性检验（T+1开盘买、100股精确费用）</b>：五日低点组合日均保本触及率 <b>${percent(ms.v1_day_mean_rate)}</b> vs 同日全市场 <b>${percent(ms.all_market_day_mean_rate)}</b>，配对差值 <b>${(ms.paired_day_diff * 100).toFixed(2)}%</b>（95% CI [${(ms.paired_day_diff_95ci[0] * 100).toFixed(2)}%, ${(ms.paired_day_diff_95ci[1] * 100).toFixed(2)}%]，p=${ms.two_sided_perm_p_value}）— <b>${ms.conclusion}</b>。</p>` : "";
      const warnTxt = (dep.warnings || []).length ? `<p style="font-size:12px;color:#b45309">环境自检提示：${dep.warnings.join("；")}</p>` : "";
      const mpBanner = mpRes
        ? `<h4 style="margin:12px 0 6px;font-size:13px">5. 分钟级个人打法 8 项预注册检验协议（${mpRes.protocol_version || ""}）</h4>
           <p class="muted" style="font-size:12px">当前状态：<b>${mpRes.readiness_label || "--"}</b>（已归档完整交易日 ${count(mpRes.observed_archive?.distinct_complete_trading_days)} · 完整股票日 ${count(mpRes.observed_archive?.complete_stock_days)}）。${mpRes.note || ""}</p>`
        : "";

      box.innerHTML = `
        <div class="card-head research-toolbar">
          <div>
            <h3 class="card-title">v1.10.4.3 前向数据完整性、共形校准与可执行回测复核（${count(pm.panel_symbols)} 只主板股 · ${count(pm.panel_rows ?? pm.panel_rows_with_features)} 条日线）</h3>
            <p class="muted">严格 Purge+Embargo 隔离、上证交易日历对齐、原始未复权口径隔离、零未来涨跌幅过滤；2026 为历史复核，2027 锁定正式前向评价协议（${lbRes?.protocol_version || "2027-forward-protocol-v1"}）。完整保留历史 v1.10.0 / v1.10.3 / v1.10.4 / v1.10.4.1 / v1.10.4.2 存档。</p>
          </div>
        </div>
        <h4 style="margin:8px 0 6px;font-size:13px">1. 研究版本演进对照</h4>
        ${mkTbl(["版本", "口径说明", "股票数", "样本行", "评估窗口", "无泄漏隔离"], histRows)}
        ${calRows.length ? `<h4 style="margin:12px 0 6px;font-size:13px">2. 80% 预测区间校准对照（2026 复核测试 · 覆盖率 / Interval Score，在线满40独立交易日按单模型隔离启用因果滚动共形）</h4>${mkTbl(["周期", "全局分裂共形 (覆盖/IS)", "波动率标准化共形 (覆盖/IS)", "因果滚动共形 (覆盖/IS)", "标准化80%均宽"], calRows)}` : ""}
        <h4 style="margin:12px 0 6px;font-size:13px">3. 五日低点组合可执行退出规则（T+1开盘买、T+2~T+4合法卖、100股精确费用与跌停延续）</h4>
        ${msBanner}
        ${mkTbl(["退出规则", "成交笔数", "费后均值", "胜率", "盈亏比", "P10 ~ P90", "同日未知/跌停顺延"], execRows)}
        <h4 style="margin:12px 0 6px;font-size:13px">4. 在线模型真实激活状态与按特征模式隔离的前向排行榜（20日初观 / 30日候选门槛）</h4>
        <p class="muted" style="font-size:12px">当前模型包：<b>${bundle.available ? (bundle.manifest?.model_bundle_version + " · JSON验签=" + (bundle.json_sha_ok ? "通过" : "失败") + " · 树模型验签=" + (bundle.pkl_sha_ok ? "通过" : "未通过")) : "未加载"}</b> · 特征版本 ${bundle.manifest?.feature_version || "--"}（降级 ${bundle.manifest?.feature_version_degraded || "--"}）${exclTxt} · 仅供研究对照，绝不自动放宽硬止损。</p>
        ${cohortLine}
        ${covLine}
        ${warnTxt}
        ${modelStatusRows.length ? mkTbl(["模型", "激活状态", "类别", "原因说明"], modelStatusRows) : ""}
        ${liveRows.length ? `<div style="margin-top:8px">${mkTbl(["周期 / 模型", "特征模式", "已冻结(覆盖)", "已核验(配对日)", "MAE / RMSE", "配对Skill", "80%覆盖(均宽/固基线)", "生命周期"], liveRows)}</div>` : "<p class='muted' style='font-size:12px;margin-top:6px'>尚无已冻结正式前向日线预测记录（迟到、15:05前未确认与补算已强制排除）；后台调度器在冻结窗口内运行后将自动冻结并到期核验。</p>"}
        ${mpBanner}
      `;
    } catch (e) {
      box.innerHTML = `<p class="muted">加载 v1.10.4.3 扩展研究失败：${e.message}</p>`;
    }
  }

  return {
    open: () => {
      if (!result && !loading) loadBuiltIn();
      loadV1104Extended();
    },
  };
})();
