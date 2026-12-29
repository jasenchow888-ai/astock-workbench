(async function storagePanel() {
  const el = id => document.getElementById(id);
  const recovery = !!el("choices");
  const result = el(recovery ? "result" : "backupResult");
  let busy = false;
  async function request(action, body = {}) {
    const r = await fetch("/api/storage" + (action ? "/" + action : ""), action ? {
      method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)
    } : {});
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail);
    return data;
  }
  async function run(fn) {
    if (busy) return;
    busy = true;
    result.textContent = "正在核对，请勿关闭窗口…";
    try { result.textContent = await fn(); }
    catch(e) { result.textContent = e.message; }
    finally { busy = false; }
  }
  function describe(x) {
    return x.path + " ｜ " + (x.error || ("实盘未平 " + x.real + " 笔 / " + x.codes +
      " 股种，历史已平 " + x.history + "，模拟 " + x.paper + "，星标 " + x.stars +
      "，最近成交 " + (x.last || "无") + "，日线文件 " + x.daily + "（最新 " + (x.latest_daily || "未知") + "，待核 " + x.unchecked_csv + "） ，ID " + (x.id || "旧库") +
      (x.external ? "，外部行情（须单独确认）" + x.external : "")));
  }
  const status = await request();
  const details = (status.reason || "") + " ｜ " + status.path + " ｜ 账本 ID " + (status.id || "待绑定") +
    " ｜ 最近成功备份 " + (status.backup.time || "暂无") + " " + (status.backup.path || "") +
    " ｜ 启动任务 " + status.task.status + " " + (status.task.target || "");
  if (!recovery) {
    el("storageStatus").textContent = details;
    el("backupNow").onclick = () => run(async () => {
      const x = await request("backup", {other: el("extraBackup").value.trim()});
      return "已完成本机完整备份 " + x.backup.time + " " + x.backup.path;
    });
    el("openStorage").onclick = () => run(async () => { await request("open"); return "已打开"; });
    el("seeRestore").onclick = () => run(async () =>
      (await request("preview",{source:el("restoreSource").value.trim()})).items.map(describe).join("\n"));
    el("findStorage").onclick = () => run(async () => {
      if (!confirm("现在备份，下次启动暂停监控并进入找回与恢复页？")) return "已取消";
      await request("recover");
      return "请关闭服务窗口，再双击启动，进入恢复预览。";
    });
    return;
  }
  el("status").textContent = details;
  el("target").value = status.id ? status.path + "-restored-" + Date.now() : status.default;
  const restart = "操作完成。请关闭服务窗口并重新启动工作台，以载入已验证的绑定。";
  function apply(item, reuse=false) {
    return run(async () => {
      const dest = reuse ? item.path : el("target").value.trim();
      if (!confirm((item ? describe(item) : "明确建立空账本，不导入旧数据") +
          "\n目标 " + dest + "\n已确认旧版和旧任务停止，确认切换？")) return "已取消";
      await request("bind",{source:item?.path, fresh:!item, target:dest, confirmed:true, reuse,
        external:!reuse && item ? el("external").value.trim() : ""});
      return restart;
    });
  }
  el("fresh").hidden = !!status.id || status.pending || !status.reason.startsWith("首次");
  el("fresh").onclick = () => apply(null);
  el("cancel").hidden = status.pending || !status.id;
  el("cancel").onclick = () => run(async () => { await request("cancel"); return restart; });
  el("preview").onclick = () => run(async () => {
    el("choices").replaceChildren();
    const {items} = await request("preview",{source:el("source").value.trim()});
    items.forEach(item => {
      const row = document.createElement("div");
      row.textContent = describe(item);
      if (!item.error) {
        const btn = document.createElement("button");
        btn.className = "btn btn-primary";
        btn.textContent = items.length === 1 ? "沿用并迁移副本" : "选此库恢复到新目录";
        btn.onclick = () => apply(item);
        row.append(btn);
        if (item.id && !item.path.includes("snapshot-")) {
          const bind = document.createElement("button");
          bind.className = "btn";
          bind.textContent = "重新绑定已升级目录";
          bind.onclick = () => apply(item,true);
          row.append(bind);
        }
      }
      el("choices").append(row);
    });
    return status.restart ? restart : "找到 " + items.length + " 个候选，未自动选择。";
  });
  if (status.upgrade) {
    const upgrade=document.createElement("button");
    upgrade.className="btn btn-primary";
    upgrade.textContent="备份并升级已绑定账本";
    el("status").after(upgrade);
    upgrade.onclick=()=>run(async()=>{
      if(!confirm("已退出旧版，确认在完整备份后升级绑定账本？"+status.path))return "已取消";
      await request("upgrade",{confirmed:true});
      return restart;
    });
  }
  el("preview").click();
})();
