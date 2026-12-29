// Local execution records only. All allocations and amounts come from the ledger.
const positionsView = (() => {
 const today=()=>new Date(Date.now()+28800000).toISOString().slice(0,10);
 const time=id=>$(id).value.length===5?$(id).value+":00":$(id).value;
 const fee=id=>$(id).value===""?null:Number($(id).value);
 const num=(n,d=2)=>n==null?"待核":Number(n).toFixed(d);
 const post=(path,body)=>api("/api/ledger/"+path,{method:"POST",body});
 const run=fn=>async(...args)=>{try{await fn(...args)}catch(e){toast(e.message)}};
 async function refresh(){
   await loadOverview();loadWatchlist();
   if(state.page==="journal")loadJournalPage();
   if(state.currentCode && state.currentDetail)refreshCurrentChartLive(true);
 }
 let draft;
 function render(data){
   const body=$("dashHoldingsBody");
   const expanded=new Set([...body.querySelectorAll("details[open]")].map(a=>a.id));
   body.innerHTML=data.positions.map((p,i)=>{
     const lots=p.batches.map(t=>data.holdings.find(h=>h.id===t.id)||t);
     const first=lots[0].id;
     const risk=t=>!t.quote_valid?"报价待核":t.q4?.hit_hard_stop?"硬止损触及":t.q4?.hit_soft_stop?"软止损区":t.q4?.hit_target?"达到目标":t.q4?.over_days?"计划到期":"持有观察";
     return `<tr><td><b>${esc(p.name)}</b><br>${p.code} · ${esc(p.account_id)}</td>
       <td>${p.total} / ${p.sellable} / ${p.locked}<br><small>本地估算</small></td>
       <td>${num(p.diluted,5)}<br>${num(p.price)}</td>
       <td>${num(p.today_pnl)}<br>${num(p.total_pnl)}</td>
       <td>${data.ledger.net_value>0&&p.price?num(100*p.total*p.price/data.ledger.net_value,1)+"%":"待核"}<br>${num(p.breakeven)}</td>
       <td>${lots.map(t=>[t.soft_stop,t.hard_stop,t.target_price].map(x=>num(x||null)).join(" / ")).join("<br>")}</td>
       <td>${lots.map(t=>risk(t)+" · "+t.shares+"股").join("<br>")}${p.review?" · 流水待核":""}</td>
       <td><button class="btn btn-sm" onclick="jumpToChart('${p.code}',${first})">看图</button>
       <button class="btn btn-sm" onclick="positionsView.add(${i})">加买记录</button>
       <button class="btn btn-sm btn-danger" onclick="openSellModal(${first})">卖出记录</button></td></tr>
       <tr><td colspan="8"><details id="lot${first}" ${expanded.has("lot"+first)?"open":""}><summary>展开批次与计算依据 · ${p.code}</summary>
       成交均价 ${num(p.raw,5)} · 含费均价 ${num(p.lot_cost,5)} · 周期净投入 ${num(p.base)} ÷ ${p.total} 股 = 摊薄 ${num(p.diluted,5)}<br>
       本周期已实现 ${num(p.realized)} + 剩余浮盈 ${num(p.unrealized)}（未扣未来卖费） · 估计卖费 ${num(p.sell_fee)} · 整仓保本仅供未来试算<br>
       ${lots.map(t=>`${t.buy_date} · ${esc(t.strategy_name)} · 余 ${t.shares} 股 × ${t.buy_price} · 买费余 ${t.buy_fee} · 峰值 ${t.peak_price||"待核"} <button class="btn btn-sm" onclick="openEditTradeModal(${t.id})">调整保护价</button>`).join("<br>")}
       <hr>${p.cycle.map(f=>`${f.day} ${f.clock||"时间未知"} · ${f.side==="buy"?"买":"卖"} ${f.qty} 股 × ${num(f.price/100)} · ${esc(f.origin)} · 费用 ${num(f.fee/100)}（${f.basis==="confirmed"?"已录入":f.basis==="legacy"?"旧记录":"估算"}）`).join("<br>")}</details></td></tr>`;
   }).join("")||'<tr><td colspan="8">暂无实盘持仓</td></tr>';
 }
 function open(id){
   const t=[...(state.overview?.holdings||[]),...state.journalTrades].find(x=>x.id===id);
   if(!t)return toast("请刷新持仓");
   draft={code:t.code,account_type:t.account_type,account_id:t.account_id||"default",request_id:crypto.randomUUID()};
   const p=t.account_type==="real"&&state.overview?.positions.find(x=>x.batches.some(b=>b.id===id));
   $("sellModalTitle").textContent=t.name+" · "+(p?`实盘 ${p.total} 股，估计可卖 ${p.sellable}，锁定 ${p.locked}`:"按成交日预览 FIFO");
   $("sell_date").value=today();
   for(const field of ["qty","price","fee","review","time"])$("sell_"+field).value="";
   openModal("sellModalBackdrop");
 }
 async function sell(){
   const b=$("btnConfirmSell");if(b.disabled)return;b.disabled=true;
   try{
     const body={...draft,shares:Number($("sell_qty").value),sell_date:$("sell_date").value,sell_price:Number($("sell_price").value),
       sell_fee:fee("sell_fee"),execution_time:time("sell_time"),sell_reason:$("sell_reason").value,review_note:$("sell_review").value};
     const r=await post("sales/preview",body);
     const details=r.allocations.map(a=>`批次 #${a.trade_id} 分配 ${a.qty} 股，净额 ${num(a.realized/100)} 元`).join("\n");
     if(!confirm(`确认记录已发生的${body.account_type==="real"?"实盘":"模拟"}成交？本地 FIFO\n${details}\n卖费 ${r.sell_fee}（${r.estimated?"估算":"已录入"}），现金变化 ${r.cash_delta}，已实现 ${r.realized}\n剩余 ${r.total} 股，当日可卖余额 ${r.available} 股`))return;
     await post("sales/confirm",{...body,preview_id:r.preview_id});
     closeModal("sellModalBackdrop");toast("已记录成交");await refresh();
   }finally{b.disabled=false}
 }
 async function fills(){
   const r=await api("/api/ledger/fills");
   $("brokerRows").innerHTML="待核事项 "+r.review.length+" 条<br>"+r.fills.map(f=>`${esc(f.account)} · ${f.code} · ${esc(f.day)} ${f.side==="buy"?"买入":"卖出"} ${f.qty} 股 × ${num(f.price/100)} · 费用 ${num(f.fee/100)} ${f.basis==="estimated"?"估算":""} ${f.side==="sell"&&!f.legacy_id?`<button class="btn btn-sm" onclick="positionsView.reverse(${f.id})">冲销预览</button>`:""}`).join("<br>");
 }
 async function reverse(id){
   const p=await post("reverse/"+id,{});
   if(!confirm(`冲销 ${p.code} 已录卖出并恢复 ${p.restore} 股？现金变化 ${p.cash_delta} 元。仅更正本地记录。`))return;
   await post("reverse/"+id,{confirmed:true});await refresh();await fills();
 }
 async function importFile(){
   const file=$("brokerFile").files[0];if(!file||file.size>1000000)return toast("请选择 1 MB 内的 CSV");
   const text=new TextDecoder($("fileEncoding").value,{fatal:true}).decode(await file.arrayBuffer());
   const r=await post("import",{text});
   $("brokerRows").innerHTML='<button id="applyCsv" class="btn">确认导入非重复项</button><br>'+r.rows.map(f=>`${esc(f.day)} · ${f.code} ${f.side==="buy"?"买入":"卖出"} ${f.qty} × ${f.price} 费用 ${f.fee} · ${f.duplicate?"重复跳过":"新增"}`).join("<br>");
   $("applyCsv").onclick=run(async()=>{if(confirm("已核对手工重复项、账户和费用，确认备份后导入实盘？")){await post("import",{text,preview_id:r.preview_id});await refresh();await fills()}});
 }
 async function transfer(){
   const day=prompt("实际出入金日期",today());if(!day)return;
   const amount=Number(prompt("默认账户入金为正，出金为负。已计入本金或净转入的款项勿重复记录。"));
   if(!amount||!confirm(`确认记录 ${day} 金额 ${amount} 元？`))return;
   await post("transfer",{amount,day,request_id:crypto.randomUUID()});await refresh();
 }
 async function snapshot(){
   const cash=Number(prompt("券商可用资金（元），只作对账，不自动改账"));
   if(!Number.isFinite(cash))return;
   const frozen=Number(prompt("券商冻结资金（元）","0")||0);
   const r=await post("snapshot/preview",{cash,frozen_cash:frozen,day:today(),request_id:crypto.randomUUID()});
   if(!confirm(`本地估计 ${r.local_cash??"待核"}，券商 ${r.broker_cash}，差额 ${r.cash_diff??"待核"}。确认保存快照？不会改账本。`))return;
   await post("snapshot/confirm",{cash,frozen_cash:frozen,day:today(),request_id:crypto.randomUUID()});
   toast(r.matched?"快照与本地估计一致":"已记录差异，请继续核对成交和出入金");
 }
 async function freeze(){
   const code=prompt("冻结股份代码，仅冻资金可留空")||"";
   const qty=Number(prompt("冻结股数","0")||0);
   const cash=Number(prompt("冻结资金（元）","0")||0);
   const body={code,qty,cash,day:today(),request_id:crypto.randomUUID()};
   const r=await post("freeze/preview",body);
   if(!confirm(`确认登记冻结 ${r.qty} 股 / ${r.cash} 元？`))return;
   await post("freeze/confirm",body);await refresh();
 }
 async function corporate(){
   const code=prompt("证券代码");if(!code)return;
   const kind=prompt("类型 dividend / bonus / split","dividend");
   const cash=Number(prompt("现金分红总额，送转填 0","0")||0);
   const qty_num=Number(prompt("送转或拆合分子","0")||0);
   const qty_den=Number(prompt("分母","1")||1);
   const body={code,kind,cash,qty_num,qty_den,day:today(),request_id:crypto.randomUUID()};
   const r=await post("corporate/preview",body);
   if(!confirm(`预览后 ${r.before} → ${r.after} 股，现金 ${r.cash}。确认登记？`))return;
   await post("corporate/confirm",body);await refresh();
 }
 return {time,fee,render,open,add:i=>openBuyModal(state.overview.positions[i]),sell:run(sell),importFile:run(importFile),fills:run(fills),reverse:run(reverse),transfer:run(transfer),snapshot:run(snapshot),freeze:run(freeze),corporate:run(corporate)};
})();
