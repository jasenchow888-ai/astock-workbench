const workbenchLog = (() => {
  let latest, serial=0, page=0;
  const node=id=>document.getElementById(id);
  const jobs={holding:"持仓",star:"星标",dynamic:"动态发现",app:"工作台",network:"网络",notification:"手机",domestic:"行情",scanner:"筛选",report:"复盘",forecast:"次日预判",email:"邮件",dingtalk:"钉钉",feishu:"飞书"};
  function show(data) {
    latest=data;
    if (state.page!=="operations") return;
    const m=data.monitor_state||{}, d=data.discovery||{}, s=data.market||{};
    const status = !m.thread_alive?"未运行":m.holding_protection_degraded?"报价失联或不完整":m.holding_count?("最近有效 "+(m.last_valid_at||"未知")):"无巡检样本";
    const sch = data.scheduler || {};
    const q = sch.queue_status;
    const a = sch.last_actions;
    const nq = m.notification_queue;
    const rp = d.v1_research_pool;
    const tiles=[
      ["预测任务状态", `${sch.state_label||"待命"} · 最近成功 ${sch.last_success_at||"未运行"} · 待核 ${sch.pending_count??0} / 已核 ${sch.verified_count??0} · 下次 ${sch.next_run_at||"待命"}${sch.last_error?" · 异常:"+sch.last_error:""}`],
      ["分钟与滚动预测",a?`归档 ${a.m1_archived??0} · 滚动(1~60m)+${a.rolling_generated??0}/核${a.rolling_verified??0} · 日线新冻+${a.daily_model_new_frozen??a.daily_model_generated??0} / 回读${a.daily_model_reused_frozen??0} / 核${a.daily_model_verified??0} · 过期拒${a.daily_model_expired_rejected??0} / 旧数据${a.daily_model_stale_data??0} / 写错${a.daily_model_write_failed??0}`:"待命"],
      ["分钟采集队列",q?`活跃 ${q.active_codes?.length??q.active_count??0}/${q.capacity} · 排队 ${q.queued_count??0} · 研究待采 ${q.research_waiting_count??0}`:"待核"],
      ["本地后端",data.server_time+" · v"+data.version],
      ["指数行情", (s.freshness_label||"未知")+" "+(s.quote_time||s.date||"")],
      ["持仓巡检",status+" · 下次 "+(m.next_at||"待命")],
      ["星标观察", (m.thread_alive?"运行中":"未运行")+" · "+(m.star_count??"未知")+" 只"],
      ["动态发现", d.auto_health_message||"待命"],
      ["五日低点轮转池", rp ? `${rp.status||"待命"} · 有效筛查 ${rp.scanned_this_round??0}/${rp.pool_total??0} · 覆盖 ${rp.cumulative_coverage_pct??0}% · 候选 ${rp.candidate_count??0} · 待分钟 ${rp.waiting_minute_count??0} · 队列 ${rp.minute_queue_active??0}/${rp.minute_queue_capacity??25}${rp.last_error?" · 异常:"+rp.last_error:""}` : "未启动"],
      ["行情覆盖",d.reachable_count?`${d.valid_count}/${d.reachable_count} · ${d.coverage_pct}% · ${d.last_duration_sec}s`:"未运行或待命"],
      ["手机推送与队列",(d.external_channels_configured?.join("、")||"未配置")+" · 动态"+(d.push_live_enabled?"正式":"仅观察")+(nq?.degraded?` · 队列异常(待恢复${nq.recovery_pending})`:" · 队列正常")+" · 实收待核"],
      ["桌面提醒",window.Notification?.permission==="granted"?"已授权 · 需页面在线":"未授权或不支持"],
      ["16:30 复盘",data.report?.label||"未开启"],
      ["下次扫描",d.next_scan_at||d.next_at||"待命"],
    ];
    node("runtimeTiles").innerHTML=tiles.map(([k,v])=>`<div><small>${esc(k)}</small><br>${esc(v)}</div>`).join("");
  }
  async function load(next=0){
    const id=++serial;
    page=Math.max(0,next);
    const day=node("logDate").value;
    const params=new URLSearchParams({day,page,source:node("logSource").value,symbol:node("logSymbol").value.trim(),
      severity:node("logLevel").value,reason:node("logEvent").value});
    try {
      const r=await api("/api/operations?"+params);
      if(id!==serial)return;
      node("logDate").value=r.day;
      node("downloadResearch").href="/api/reports/daily/export?day="+r.day;
      node("downloadDiagnostics").href="/api/diagnostics?day="+r.day;
      const s=r.summary,c=s.coverage,f=c.funnel;
      const labels=r.labels;
      if(node("logEvent").options.length===1) Object.entries(labels).forEach(([k,v])=>node("logEvent").add(new Option(v,k)));
      const reasons=Object.entries(c.reason_counts).map(([k,n])=>esc(labels[k]||k)+" "+n+" 轮").join(" · ");
      const duration=n=>Math.round(n/60);
      const prevMissOpen = !!node("opsMissingDetails")?.open;
      node("dailyExplanation").innerHTML=`<strong>${esc(s.rounds.scan_vs_hit_diagnosis)}</strong>
        <p>有效 ${duration(c.effective_seconds)} / 应监控 ${duration(c.expected_seconds)} 分钟 · 自动 ${s.rounds.auto_rounds} 轮 · 手动 ${s.rounds.manual_rounds} 轮 · 可评估 ${duration(c.evaluated_seconds)} 分钟</p>
        <p>形态 ${c.distinct.stage1??"未知"} 只 → 企稳 ${c.distinct.stabilized??"未知"} 只 → 终审通过 ${c.distinct.passed??"未知"} 只 · 二阶段核验 ${f.stage2_checked??"未知"} 次</p>
        <p>${reasons} · 未执行的后续条件待核</p>
        <p>首因 ${Object.entries(c.first_block||{}).map(([k,n])=>esc(labels[k]||k)+" "+n).join(" · ")||"无"} · 已知拦截 ${Object.entries(c.all_known_blocks||{}).map(([k,n])=>esc(labels[k]||k)+" "+n).join(" · ")||"无"}</p>
        <p>暂停 ${duration(c.paused_seconds||0)} 分钟 · 未运行 ${duration(c.not_running_seconds||0)} 分钟 · 按来源 ${Object.entries(c.funnel_by_source||{}).map(([k,v])=>esc(k)+" "+Object.values(v).reduce((a,b)=>a+b,0)).join(" · ")||"无"}</p>
        <p>拟推 ${s.delivery_summary.shadow_ready} · 平台接受 ${s.delivery_summary.platform_accepted} · 失败 ${s.delivery_summary.failed} · 结果未知 ${s.delivery_summary.unknown} · 手机实收待确认</p>
        <details id="opsMissingDetails" ${prevMissOpen?"open":""}><summary>缺失与异常时段 · 日志写入丢弃 ${r.lost} 条</summary>${c.missing.map(x=>esc(x.join(" "))).join("<br>")||"无记录"}</details>`;
      node("logRows").innerHTML=r.events.map(e=>`<tr><td>${esc(e.ts)}</td><td>${e.source==="auto"?"系统":"手动"}</td><td>${esc(jobs[e.job]||e.job)}</td><td>${esc(e.symbol)}</td><td class="${e.severity==="error"?"up":""}">${esc(labels[e.reason]||e.reason)}</td><td>${e.duration??"—"}</td></tr>`).join("")||'<tr><td colspan="6">此范围未采集到事件</td></tr>';
      node("logNext").disabled=r.events.length<50;
      const v=await api("/api/reports/daily?day="+r.day);
      if(v.day===node("logDate").value){
        const b=v.body;
        node("digest").textContent=b?[b.summary,"未有效观察 "+b.unobserved_seconds+" 秒 · 当日实盘成交记录 "+b.executions+" 笔",...(b.plan_diffs||[]).map(x=>(x.code||"")+" · "+x.kind),...b.positions.map(x=>x.code+" · 锁定 "+x.locked+" 股 · 周期收盘估计 "+(x.pnl??"待核")+" · 批次保护 "+x.hard.join(" / ")),b.next,"报告通道 "+(Object.entries(v.channels).map(x=>x.join(" ")).join(" / ")||"未发送")].join("\n"):"没有当日报告，需交易日 16:30 后运行后台。";
      }
      node("logPrevious").disabled=!page;
    } catch(e){toast(e.message);}
  }
  function open(){
    if(latest)show(latest);
    node("checkBackend").onclick=async()=>{
      try {const h=await api("/api/healthz",{signal:AbortSignal.timeout(4000)});node("backendDetail").textContent="本地心跳 "+h.heartbeat+" · "+(h.ready?"账本就绪":"待核对");}
      catch {node("backendDetail").textContent="本地探活失败，检查服务窗口与 127.0.0.1 代理绕过规则";}
    };
    node("pushDigest").checked=!!state.settings?.schedule?.report_push;
    node("pushDigest").onchange=async e=>{
      if(e.target.checked&&!confirm("允许在交易日向已启用的通道外发收盘汇总？")){e.target.checked=false;return;}
      try{const r=await api("/api/settings",{method:"PUT",body:{schedule:{report_push:e.target.checked}}});state.settings=r.settings;toast("复盘开关已保存");}
      catch(err){e.target.checked=!e.target.checked;toast(err.message);}
    };
    node("observeRed").checked=!!state.settings?.schedule?.watch_red;
    node("observeRed").onchange=async e=>{
      try {const r=await api("/api/settings",{method:"PUT",body:{schedule:{watch_red:e.target.checked}}});state.settings=r.settings;toast("星标观察设置已保存");}
      catch(err){e.target.checked=!e.target.checked;toast(err.message);}
    };
    node("logRefresh").onclick=()=>load();
    node("logDate").onchange=()=>load();
    node("logNext").onclick=()=>load(page+1);
    node("logPrevious").onclick=()=>load(page-1);
    load();
  }
  return {open,show};
})();
