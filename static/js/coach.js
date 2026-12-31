const chartCoach=(()=>{
 let view,serial=0,emphasis=[];
 const fmt=(x,d=2)=>x==null?"待核":Number(x).toFixed(d);
 const reasons={VOIDED:"当日作废",HOLDING:"已有持仓，加买需独立终审",WINDOW_CLOSED:"非新仓时段",MARKET_RED:"大盘红灯，逆势观察（正式策略暂不放行）",MARKET_UNCONFIRMED:"指数时效或 V1 资格待核",QUOTE_STALE:"报价过期或缺失",NO_BOOK:"盘口或成交量待核",CASH_OR_POSITION:"现金或估值待核",HISTORY:"连续日线或收盘待确认",REFERENCE:"昨收口径不同，需核对除权",WAIT_ZONE:"尚未到形态区",OVER_PRICE:"卖一高于形态区",NO_LOT:"无合规整手或结构不成立",M1_UNVERIFIED:"完整分钟企稳待终审",ANN_INCOMPLETE:"公告待终审",REVERIFY_REQUIRED:"变灯后须重检行情/资金/公告，旧观察不得自动升级"};
 const labels={HOLDING:"持仓管理",VOIDED:"当日作废",COUNTERTREND_OBSERVED:"红灯逆势观察（非正式）",PREPLAN:"盘前或休市观察",BLOCKED:"受限",WAIT_STABILIZE:"等待企稳"};
 const el=id=>document.getElementById(id);
 const line=(label,price,color="#2563eb")=>({label,price,color,dashed:true});
 const coach=el("coach");
 coach.open=localStorage.getItem("showCoach")!=="off";
 coach.ontoggle=()=>localStorage.setItem("showCoach",coach.open?"on":"off");
 function clear(){
   serial++;view=null;emphasis=[];
   el("planCard").textContent="实时交易计划 · 更新中";
   el("coachTitle").textContent="看图教练 · 核对数据中";el("coachBody").replaceChildren();
 }
 function lines(base){
   if(!view||view.code!==state.currentCode)return base;
   const t=view.holdings.flatMap(p=>p.lots).find(t=>t.id===state.selectedTrade?.id);
   return [...(t?[line("实际成本",t.price),line("硬保护",t.hard,"#dc2626"),line("软保护",t.soft,"#d97706"),line("目标",t.target,"#16a34a")]:base),...emphasis];
 }
 function highlight(key){
   const v=view;if(!v)return;
   const z=v.structure,p=v.plan;
   emphasis=emphasis.length?[]:key?[line(key,v.features[key])]:[
    line("前低",z?.low),line("前高",z?.high),line("带下沿",p?.min_buy_price),line("带上沿",p?.max_buy_price)
   ].filter(x=>x.price);
   el("chkShowLines").checked=true;recalculateAndDrawLines();
 }
 async function refresh(code,generation){
   const sequence=++serial;
   try{
     await api("/api/trade-plans/"+code+"/evaluate",{method:"POST",body:{}});
     let v;
     for(let i=0;i<16;i++){
       if(sequence!==serial||generation!==chartGeneration)return;
       v=await api("/api/trade-plans/"+code);
       if(v.status!=="waiting")break;
       await new Promise(done=>setTimeout(done,150));
     }
     if(!v.snapshot_id)throw new Error("计划待核");
     if(sequence!==serial||generation!==chartGeneration||code!==state.currentCode||v.code!==code)return;
     if(view?.snapshot_id!==v.snapshot_id)emphasis=[];
     view=v;render(v);
   }catch(e){
     if(sequence!==serial)return;
     clear();el("coachTitle").textContent="看图教练 · 暂不可用";
     el("planCard").textContent="计划不可用，请核对本地后端和行情";
   }
 }
 function render(v){
   const prevWhy=el("planWhyBlocked")?.open;
   const prevLearn=el("coachLearn")?.open;
   const prevNext=el("coachNextForecast")?.open;
   const prevTech=el("planTech")?.open;
   if(typeof prevWhy==="boolean")window._coachOpenWhy=prevWhy;
   if(typeof prevLearn==="boolean")window._coachOpenLearn=prevLearn;
   if(typeof prevNext==="boolean")window._coachOpenNext=prevNext;
   if(typeof prevTech==="boolean")window._coachOpenTech=prevTech;
   const openWhy=!!window._coachOpenWhy;
   const openLearn=!!window._coachOpenLearn;
   const openNext=!!window._coachOpenNext;
   const openTech=!!window._coachOpenTech;

   const f=v.features,z=v.structure,p=v.plan,m=p?.plan,a=v.last_audit;
   const blocks=v.reasons.map(k=>reasons[k]||k).join(" · ");
   const held=v.holdings.map((h,i)=>`<p><b>${esc(h.account_id)} · 共 ${h.total} 股</b><br>本地估计可卖 ${h.sellable} · 锁定 ${h.locked}<br>
   摊薄 ${fmt(h.diluted,5)} · 整仓保本 ${fmt(h.breakeven)}<br>可卖部分按买一估计到手 ${fmt(h.bid_proceeds)} 元</p>
   ${h.lots.map(t=>`<p>#${t.id} · ${t.qty} 股 × ${t.price} · ${t.status}<br>硬 ${fmt(t.hard)} / 软 ${fmt(t.soft)} / 目标 ${fmt(t.target)}<br>峰值 ${fmt(t.peak)} · ${t.locked?"当日不可卖，最早 "+(t.unlock||"待核"):"请核实冻结委托"}</p>`).join("")}
   ${h.sellable>=100?`<button class="btn btn-sm" onclick="chartCoach.trial(${i})">底仓做 T 双向试算</button>`:""}`).join("");
   const entry=p?`<p>观察参考 · 硬 ${fmt(p.hard_stop)} / 软 ${fmt(p.soft_stop)}<br>前高折算目标 ${fmt(p.target_price)} · 条件价<br>
   ${p.eligible?`卖一试算 ${m.rec_shares} 股 · 参考带 ${fmt(p.min_buy_price)}–${fmt(p.max_buy_price)}<br>上限占款 ${fmt(p.ceiling_metrics.buy_amt+p.ceiling_metrics.buy_fee)} 元<br>卖一净亏 ${m.hard_net_loss} / 目标净赚 ${m.target_net_profit} · 净比 ${m.exact_rr}`:esc(p.reject_reason)}</p>`:"";
   const ctBanner=(v.red_countertrend||v.plan_status==="COUNTERTREND_OBSERVED"||v.formal_allowed===false)
     ?`<div style="margin:6px 0;padding:6px 8px;border-radius:6px;background:#fef3c7;border:1px solid #f59e0b;color:#92400e;font-size:12px;">⚠ ${esc(v.formal_block_reason||"正式策略受限（仅作观察，不占正式额度与资金）")}</div>`:"";
   el("planCard").innerHTML=`<b>${held?"持仓管理":"实时交易计划 · V1"}　${v.code}</b>
   <div class="muted">${v.fresh?"行情已确认":"行情非实时 / 待核"} · ${esc(v.source_time||"时间未知")}</div>
   <div class="plan-card-quote"><div>最新<b>${fmt(v.price)}</b></div><div>卖一<b>${fmt(v.ask)}</b></div><div>买一<b>${fmt(v.bid)}</b></div></div>
   ${ctBanner}
   ${held||entry}
   <div>本地估计现金余 ${fmt(v.cash)} 元 · 占位 ${fmt(v.reserved)} 元<br>预算 ${v.budget} 元 · 最低净比 ${v.min_rr}</div>
   <b>${held?"加买":"正式入场"} ${v.formal_shares||0} 股 · ${({COUNTERTREND_OBSERVED:"红灯逆势观察",REVERIFY_REQUIRED:"需重新核验",READY:"已终审",VOID:"已作废"})[v.plan_status]||labels[v.phase]||"待核"}${v.plan_version?` · 计划版本 ${v.plan_version}`:""}</b>
   <details id="planWhyBlocked" ${openWhy?"open":""} ontoggle="window._coachOpenWhy=this.open"><summary>为什么不能入场</summary>${esc(blocks)}<p>盘中观察以当日低点暂算。正式候选另按已完成分钟低点、指数、公告、账户及额度终审。新仓 T+1，跳空、跌停可能超预算。</p>${a?`上次终审记录 · ${esc(a.status)} · ${esc(a.created_at)}，${a.shares} 股，最迟 ${esc(a.payload.expires)} 失效。仅供复盘。`:""}</details>
   ${p?.eligible?'<button class="btn btn-sm" onclick="chartCoach.fill()">加载到计算器</button>':""}
   <button class="btn btn-sm" onclick="chartCoach.highlight()">显示 / 隐藏结构线</button>
   <details class="plan-card-tech" id="planTech" ${openTech?"open":""} ontoggle="window._coachOpenTech=this.open"><summary>行情与快照诊断</summary>行情年龄 ${fmt(v.age,1)} 秒 · ${esc(v.source_time||"未知")}<br>计划 ${esc(v.plan_id)}<br>快照 ${esc(v.snapshot_id)}</details>
   ${v.cash_trust?`<div>资金可信度：${esc(v.cash_trust.label)}</div>`:""}
   ${v.portfolio?.warnings?.length?`<div>组合提示：${esc(v.portfolio.warnings.join("；"))}</div>`:""}
   ${v.exit_plan?`<div>FIFO 可卖 ${v.exit_plan.sellable} · 锁定 ${v.exit_plan.locked}${v.exit_plan.split_more_expensive?" · 分批费用高于整笔":""}</div>`:""}
   ${v.add_preview?`<div>加仓对照：现 ${v.add_preview.before.total} 股 → 若加 100 股摊薄 ${fmt(v.add_preview.after.diluted,5)}，新买锁定 ${v.add_preview.after.locked_new}。${esc(v.add_preview.note)}</div>`:""}
   ${v.expiry?.length?`<div>持有期到期 ${v.expiry.length} 笔，请人工复核。</div>`:""}`;
   el("coachTitle").textContent=`看图教练 · 日线 ${v.coach.trend} · ${labels[v.phase]||v.phase} · ${reasons[v.reasons[0]]||"待核"}`;
   el("coachBody").innerHTML=`<div>${esc(f.date||"日线未知")} · ${v.confirmed_close?"已确认收盘":"收盘或日线完整性待核"} · ${f.n||0} 根 · 盘中累计 VWAP ${fmt(v.vwap)}。其他周期单独看图。</div>
   <div>缺失状态：日线 ${esc(v.missing?.daily||"待核")} · 成交量 ${esc(v.missing?.volume||"待核")} · MACD ${esc(v.missing?.macd||"待核")} · RSI ${esc(v.missing?.rsi||"待核")} · BOLL ${esc(v.missing?.boll||"待核")}</div>
   <div>周线近况：${(v.weekly||[]).slice(-3).map(w=>`${w.start}~${w.end} 收 ${fmt(w.close)} ${w.complete?"已完成":"形成中"}`).join("；")||"周线不足"}</div>
   <button class="btn btn-sm" onclick="chartCoach.history()">历史回看</button>
   ${z?`V1 的 MA${z.n} 参考 ${fmt(z.ma)}，前五日低点 ${fmt(z.low)}，前 60 日高点 ${fmt(z.high)}。前低需企稳确认。`:"缺少连续历史，无法确认压力与支撑。"}
   <details id="coachLearn" ${openLearn?"open":""} ontoggle="window._coachOpenLearn=this.open"><summary>学习模式 · 指标、依据与反例</summary>
   ${v.coach.facts.map(x=>`<p>${["ma20","high20","low5"].includes(x.key)?`<button class="btn btn-sm" onclick="chartCoach.highlight('${x.key}')">${x.key}</button>`:x.key} ${fmt(x.observed,3)} · ${esc(x.explanation)}。${esc(x.caveat)}。</p>`).join("")}
   MACD 柱 ×2 ${fmt(f.macd,3)} · RSI14 ${fmt(f.rsi14)} · ATR14 ${fmt(f.atr14)} · K/D/J ${fmt(f.k)}/${fmt(f.d)}/${fmt(f.j)} · BOLL ${fmt(f.boll_low)}–${fmt(f.boll_high)}
   <p>均线与 MACD 相关，触轨、金叉或超卖都不能独自确认买点。板块、点时公告及分钟缺失时保留未知。</p></details>
   <details id="coachNextForecast" ${openNext?"open":""} ontoggle="window._coachOpenNext=this.open"><summary>次日预判 · 暂无可靠概率</summary>${v.coach.next.map(esc).join("<br>")}<br>未通过样本外验证，形态强弱不能替代盈利概率。<div id="forecastSaved"></div><button class="btn btn-sm" onclick="chartCoach.save()">更新收盘证据</button></details>`;
   api("/api/stocks/"+v.code+"/forecast").then(x=>{
     if(view!==v)return;
     const a=x.assessment||{};
     const counts=a.historical_counts?`已核实隔夜 高${a.historical_counts.up}/平${a.historical_counts.flat}/低${a.historical_counts.down}，样本 ${a.historical_counts.samples}`:"缺少已核实原始隔夜样本";
     el("forecastSaved").textContent=[
       x.record?`历史快照 ${x.record.day} → ${x.record.target} · 收盘 ${x.record.close}`:"尚无收盘快照",
       `参考价 ${a.reference??"待核"} · 目标日 ${a.target||"待核"}`,
       a.probability_note||"暂无可靠概率",
       counts,
       `资金 ${a.cash?.label||"待核"} · ${a.overnight_risk||""}`,
       x.outcome?`次日开盘 ${x.outcome.open??"待核"} · 09:45 ${x.outcome.at_0945??"待核"} · 标签 ${x.outcome.label??"未知"}`:"次日结果待核"
     ].join(" · ");
   }).catch(()=>{});
 }
 function fill(){
   if(!view?.plan?.eligible)return;
   const p=view.plan;el("chkCalcAutoLink").checked=false;
   for(const [k,x] of Object.entries({BuyPrice:p.buy_price,HardStop:p.hard_stop,SoftStop:p.soft_stop,TargetPrice:p.target_price,Shares:p.plan.rec_shares}))el("calc"+k).value=x;
   recalculateAndDrawLines();
 }
 async function trial(i){
   const v=view,account_id=v.holdings[i].account_id;
   const data={account_id,ledger_revision:v.ledger_revision};
   for(const [k,label] of Object.entries({buy:"假设买价",sell:"假设卖价",shares:"整手股数",slippage:"两腿滑点总额",minimum:"最低净差额"})){
     const s=prompt(label);if(!s)return;data[k]=Number(s);
   }
   try{
     const r=await api("/api/trade-plans/"+v.code+"/preview",{method:"POST",body:data});
     if(view?.code===v.code)alert(`仅作等量试算，新买仍需终审。买费 ${r.buy_fee}，卖费 ${r.sell_fee}，最小价差 ${r.min_gap}，净改善 ${r.improvement} 元。摊薄 ${fmt(r.diluted,5)}，锁定 ${r.locked} 股。\n先买需 ${r.buy_first_cash} 元，卖不出余 ${r.only_buy} 股。先卖若未回补余 ${r.only_sell} 股，按试算价回补另需 ${r.sell_first_cash} 元。`);
   }catch(e){toast(e.message)}
 }
 async function save(){
   const code=view.code;
   try{
     const job=await api("/api/forecast/jobs",{method:"POST",body:{codes:[code]}});
     for(let i=0;i<12;i++){
       await new Promise(resolve=>setTimeout(resolve,600));
       if(view?.code!==code)return;
       const v=await api("/api/forecast/jobs/"+job.id);
       if(v.status==="queued")continue;
       return toast(v.saved?"已核对当日收盘快照":"缺少已确认收盘或任务失败，保留历史结果");
     }
     toast("任务仍在后台处理");
   }catch(e){toast(e.message)}
 }
 async function history(){
   const code=view?.code;if(!code)return;
   try{
     const r=await api("/api/trade-plans/"+code+"/history");
     const last=r.records?.[0];
     toast(last?`历史快照 ${last.as_of} · ${last.body.phase} · 正式 ${last.body.formal_shares||0} 股`:"尚无保存的教练快照");
   }catch(e){toast(e.message)}
 }
 return {clear,lines,refresh,highlight,trial,fill,save,history};
})();
