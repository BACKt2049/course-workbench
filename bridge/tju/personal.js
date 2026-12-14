/* Local desktop and authenticated workbench only. */
"use strict";
const personal = (() => {
  let roles = [];
  const providers = {wechat:"微信", qq:"QQ", wecom:"企业微信"};
  const delivery = {none:"自用",required:"需要交付",pending:"待交付",delivered:"已交付",confirmed:"已确认交付",candidate:"交付待确认",revoked:"已撤销",dismissed:"已忽略"};
  const check = (group,value,label,on=false) => `<label class="by-check"><input type="checkbox" name="${group}" value="${esc(value)}" ${on?"checked":""}>${esc(label)}</label>`;
  const checks = (name) => [...document.querySelectorAll(`#detail input[name="${name}"]:checked`)].map(n=>n.value);
  const roleChecks = (ids=[]) => roles.map(r=>check("identity",r.role_id,r.icon+"　"+r.name,ids.includes(r.role_id))).join("");
  const badge = (r) => `<span class="by-role" style="--role:${esc(r.color)}">${esc(r.icon)} · ${esc(r.name)}</span>`;
  const badges = t => roles.filter(r=>t.roles?.includes(r.role_id)).map(badge).join("");
  const on = (id,fn) => { if ($(id)) $(id).onclick = e=>safely(fn,e.currentTarget); };
  const value = k => $("f-"+k).value.trim();
  function init(data) {
    roles=data.roles;
    const selected=$("roleFilter").value;
    $("roleFilter").innerHTML='<option value="">全部身份</option><option value="none">未分类</option>'+
      roles.map(r=>`<option value="${esc(r.role_id)}">${esc(r.name)}</option>`).join("");
    $("roleFilter").value=selected;
  }
  function filter(t) {
    const key=$("roleFilter").value;
    return (!key || (key==="none"?!t.roles.length:t.roles.includes(key))) && (!$("noDue").checked||!t.deadline);
  }
  function manageRoles(){
    $("list").innerHTML=`<div class="by-between"><p class="muted">同一任务可归入多个身份，清单只计一次。</p><button class="primary" id="addRole">新建身份</button></div>
      <div class="by-grid">${roles.map((r,i)=>`<button class="panel by-provider" data-role-index="${i}">${badge(r)}<strong>${esc(r.name)}</strong>
      <small>${tasks.filter(t=>t.roles.includes(r.role_id)&&!archive(t)).length} 项待办　/　归档到 ${esc(r.folder)}</small></button>`).join("")}</div>`;
    on("addRole",()=>editRole({}));
    $("list").querySelectorAll("[data-role-index]").forEach(btn=>btn.onclick=()=>editRole(roles[btn.dataset.roleIndex]));
  }
  function editRole(r){
    panel(r.name?"编辑身份":"新建身份",input("name","身份名称",r.name)+input("icon","图标或简称",r.icon||"学")+
      input("color","标识颜色",r.color||"#075793")+input("folder","归档目录名",r.folder)+
      '<button class="primary" id="saveRole">保存身份</button>');
    $("f-color").type="color";
    on("saveRole",async()=>{
      await api(r.role_id?"roles/"+r.role_id:"roles",r.role_id?"PATCH":"POST",{expected_revision:r.revision||0,
        name:value("name"),icon:value("icon"),color:value("color"),folder:value("folder")||value("name")});
      $("drawer").close(); await load();
    });
  }
  async function systemSettings(){
    const card = $("systemSettings").content.firstElementChild.cloneNode(true);
    $("list").prepend(card);
    const toggle = card.querySelector("#systemAutostart");
    const result = card.querySelector("#systemResult");
    on("systemUpdate", async()=>{
      result.textContent = "正在检查…";
      try {
        const info = await api("system/updates/check", "POST", {});
        if (info.ok === false) {
          result.textContent = info.error || "检查更新失败，请稍后重试";
          return;
        }
        result.textContent = info.has_update ? "发现 v"+info.latest_version+"，请在桌面端更新" : "已是最新版本";
      } catch (e) {
        result.textContent = e?.message || "检查失败，请重试";
        throw e;
      }
    });
    on("systemDiagnostics", async()=>{
      const d = await api("system/diagnostics");
      if(card.isConnected) panel("脱敏诊断", "<pre>"+esc(JSON.stringify(d,null,2))+"</pre>");
    });
    const data = await api("system/status");
    if (!card.isConnected) return;
    const mode = {git:"Git 源码版",zip:"ZIP 版",installer:"Windows 安装版"}[data.install_mode] || data.install_mode || "";
    card.querySelector("#systemVersion").textContent =
      "v"+data.version+" · "+mode+" · "+data.data_directory+(data.autostart.supported?"":" · 当前环境不支持自启");
    toggle.checked = data.autostart.enabled;
    toggle.disabled = !data.autostart.supported;
    toggle.onchange = ()=>safely(async()=>{
      const enabled = toggle.checked;
      try {
        const status = await api("system/autostart", "POST", {enabled});
        toggle.checked = status.enabled;
        if (status.ok === false) {
          result.textContent = status.error || "无法保存当前用户的自启设置";
        }
      } catch (e) {
        toggle.checked = !enabled;
        throw e;
      }
    },toggle);
  }
  async function sources(){
    const [stats,school] = await Promise.all([api("providers"),api("campus/status")]);
    if(view!=="sources")return;
    $("list").insertAdjacentHTML("afterbegin",`<div class="by-between"><h2>消息来源</h2><span class="muted">仅在本机选择会话 · 默认不采集</span></div>
      <div class="by-grid">${stats.providers.map(p=>`<button class="panel by-provider" data-provider="${p.provider}">
      <strong>${providers[p.provider]}　→</strong><span>${p.messages} 条消息 · ${p.tasks} 项任务</span>
      <small>最近采集　${esc(p.collected||"暂无")}</small><small>最近提炼　${esc(p.processed||"暂无")}</small>
      <small>最近落库　${esc(p.stored||"暂无")}</small></button>`).join("")}</div>
      ${Object.values(school.platforms).filter(p=>p.state==="expired").map(p=>`<p class="note">${esc(p.label)}登录已过期，请到课程平台重新扫码。</p>`).join("")}
      <h2>校园与个人资料</h2><div class="by-grid">${Object.entries(school.platforms).map(([key,p])=>`<button class="panel by-provider" data-site="${key}"><strong>${esc(p.label)}　→</strong><span>${p.connected?"已保存登录":"扫码连接"}</span><small>${esc(p.message)}</small></button>`).join("")}
      <button id="zhihu" class="panel by-provider"><strong>知乎　→</strong><span>导入链接、摘录和补充要求</span><small>可手选本地材料</small></button></div><h2>会话规则</h2>`);
    safely(systemSettings);
    on("zhihu",importArticle);
    $("list").querySelectorAll("[data-provider]").forEach(b=>b.onclick=()=>safely(()=>directory(b.dataset.provider),b));
    $("list").querySelectorAll("[data-site]").forEach(b=>b.onclick=()=>safely(async()=>{
      await go("platforms");
      const target=document.querySelector(`[data-campus-site="${b.dataset.site}"]`);
      target?.scrollIntoView({block:"center"}); target?.querySelector("button")?.focus();
    },b));
  }
  function presets(){
    return `<div id="presets" role="group" aria-label="采集预设">
      <button data-preset="focus">重要通知<small>重点关注，按语义判断</small></button>
      <button data-preset="normal">普通会话<small>普通群聊先筛关键词</small></button>
      <button data-preset="paused">暂不采集<small>暂停，保留已有任务</small></button>
    </div>`;
  }
  function bindPresets(batch=false){
    const field=k=>$("f-"+k);
    const buttons=$("presets").querySelectorAll("button");
    function reflect(){
      const op=batch?value("operation"):value("collection")==="on"?value("priority"):value("collection");
      const sel=["paused","excluded","off"].includes(op)?"paused":op;
      buttons.forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.preset===sel)));
    }
    buttons.forEach(b=>b.onclick=()=>{
      const preset=b.dataset.preset;
      if(batch){
        field("operation").value=preset;
        field("operation").dataset.preset=preset;
      }
      else{
        field("collection").value=preset==="paused"?"paused":"on";
        if(preset!=="paused"){
          field("priority").value=preset;
          field("mode").value="related";
        }
      }
      reflect();
    });
    for(const k of batch?["operation"]:["collection","priority"])field(k).onchange=reflect;
    reflect();
  }
  async function directory(key){
    const route="providers/"+key+"/conversations";
    panel(providers[key]+" · 选择会话",'<p role="status">正在读取本机目录…</p>');
    let data;
    try { data=await api(route); }
    catch {
      $("detail").innerHTML='<p>无法读取会话目录。请检查桌面端的连接设置及当前登录账号。</p><button id="retryDir">重试</button>';
      on("retryDir",()=>directory(key)); return;
    }
    if(!$("drawer").open)return;
    const items=data.conversations, selected=new Set();
    panel(providers[key]+" · 选择会话",`<p class="muted">${data.blocked?"已停用":data.connected?"已连接":"尚未连接"} · 账号 ${esc(data.account_key.slice(0,8))} · 可见 ${data.visible} 个会话</p>`+
      (data.needs_restart?'<p class="note">微信服务版本较旧，请更新并重启以识别引用和文件。</p>':"")+
      (data.mode==="all"?'<p class="note">当前默认采集所有未排除的会话。可在高级设置中修改范围。</p>':"")+
      presets()+'<details id="advancedScope"><summary>高级设置（按需展开）</summary>'+
      choice("scope","采集范围",{selected:"仅选中的会话",all:"默认采集，手动排除"},data.mode)+
      check("strict",1,"严格模式 · 停用无法预先筛选的批量接口",data.strict)+
      (data.blocked?'<p>此来源为批量接口，严格模式下已停用。</p>':"")+
      (data.legacy.length?`<details><summary>核对旧名单 · 不自动启用</summary><p>${esc(data.legacy.join("、"))}</p></details>`:"")+
      '</details><div class="flex">'+input("query","搜索名称或 ID")+choice("kind","会话类型",{all:"全部",group:"群聊",private:"私聊"},"all")+
      '</div><div class="by-between"><button id="selectPage">全选搜索结果</button><span id="picked"></span><button id="clearPage">清空选择</button></div><div id="directory"></div>'+
      '<details id="batchOptions"><summary>高级批量操作与回看</summary>'+
      choice("operation","批量操作",{on:"启用",focus:"重点关注",normal:"普通关注",paused:"暂停",excluded:"排除",off:"取消选择",retain:"仅更新设置"},"normal")+
      '<details><summary>默认身份、模型和材料</summary>'+check("replace",1,"更新所选会话的默认身份（可清空）")+
      '<div class="by-chips">'+roleChecks()+'</div>'+choice("model","模型",{"":"保持原设置",configured:"已配置模型",local:"仅本机"},"")+
      choice("files","附件权限",{"":"保持原设置",yes:"允许关联",no:"禁止关联"},"")+input("days","保留天数（空白不改）")+'</details>'+
      '<details><summary>指定历史回看范围</summary><div class="flex">'+input("from","开始日期")+input("to","结束日期")+
      '</div></details></details><p class="muted">仅勾选要更改的会话。新启用从现在开始，不填日期不回看。下次巡检生效。</p><button class="primary" id="applyScope">保存采集范围</button>');
    bindPresets(true);
    $("f-from").type=$("f-to").type="date";
    const matches=()=>items.filter(x=>(value("kind")==="all"||value("kind")===x.chat_type)&&(x.name+x.talker).toLowerCase().includes(value("query").toLowerCase()));
    function draw(){
      $("directory").innerHTML=matches().map(x=>`<div class="by-between">${check("chat",x.talker,x.name,selected.has(x.talker))}
        <small>${x.legacy?"旧名单 · ":""}${x.chat_type==="group"?"群聊":"私聊"} · ${x.enabled?(x.policy?.priority==="focus"?"重点":"已启用"):x.policy?.collection==="paused"?"暂停":"未采集"}</small></div>`).join("")||"<p>没有匹配的会话</p>";
      $("picked").textContent="已勾选 "+selected.size+" 项";
    }
    $("directory").onchange=e=>{
      if(e.target.checked)selected.add(e.target.value);else selected.delete(e.target.value);
      $("picked").textContent="已勾选 "+selected.size+" 项";
    };
    $("f-query").oninput=$("f-kind").onchange=draw;
    on("selectPage",()=>{matches().forEach(x=>selected.add(x.talker));draw()});
    on("clearPage",()=>{selected.clear();draw()});
    draw();
    on("applyScope",async()=>{
      const op=value("operation"), mode=value("scope"),history=[value("from"),value("to")];
      if(history.some(Boolean)&&!history.every(Boolean))throw Error("请选择完整回看范围");
      if(mode==="all"&&data.mode!=="all"&&!confirm("启用默认采集会包含此账号今后新增的会话。继续吗？"))return;
      const conversations=items.filter(x=>selected.has(x.talker)).map(x=>{
        const policy={};
        if(op!=="retain")policy.collection=["paused","excluded"].includes(op)?op:"on";
        if(["focus","normal"].includes(op)){
          policy.priority=op;
          if($("f-operation").dataset.preset===op)policy.mode="related";
        }
        if(value("model"))policy.model=value("model");
        if(value("files"))policy.attachments=value("files")==="yes";
        if(value("days"))policy.retain_days=Number(value("days"));
        return {talker:x.talker,name:x.name,chat_type:x.chat_type,revision:x.revision||0,
          selected:op!=="off",preserve_selection:op==="retain",policy,
          ...(checks("replace").length?{roles:checks("identity")}:{}),...(history[0]?{history}:{})};
      });
      await api(route,"PATCH",{expected_revision:data.revision,account_key:data.account_key,mode,strict:!!checks("strict").length,conversations});
      $("drawer").close();await load();toast("已保存采集范围");
    });
  }

  async function upload(file,t) {
    if(!file)return t;
    if(file.size>16*1024*1024||!file.size)throw Error("请选择 16 MB 以内的非空文件");
    const content=await new Promise((resolve,reject)=>{
      const reader=new FileReader();
      reader.onerror=()=>reject(Error("无法读取文件"));
      reader.onload=()=>resolve(reader.result.split(",")[1]);
      reader.readAsDataURL(file);
    });
    return (await api("tasks/"+t.task_uuid+"/attachments","POST",{expected_revision:t.revision,name:file.name,content})).task;
  }
  function importArticle(){
    panel("导入知乎资料",input("title","任务名称")+input("url","知乎链接")+input("excerpt","摘录","",true)+input("notes","补充要求","",true)+
      '<label>本地附件<input type="file" id="articleFile"></label><button class="primary" id="saveArticle">导入并查看</button>');
    on("saveArticle",async()=>{
      const file=$("articleFile").files[0];
      const {task}=await api("imports/zhihu","POST",{expected_revision:0,title:value("title"),url:value("url"),excerpt:value("excerpt"),notes:value("notes")});
      try {await upload(file,task)} finally {await load();await detail(task.task_uuid)}
    });
  }
  function evidencePicker(t,mutation){
    const pane=$("linkEvidence");
    if(!pane)return;
    pane.ontoggle=()=>safely(async()=>{
      if(!pane.open||$("pickMessage").childElementCount)return;
      const target=$("pickMessage");
      const rows=(await api("sources")).sources.filter(s=>s.enabled&&s.policy.retain_days&&
        (t.source_platform==="manual"||t.source_platform===s.provider));
      if(!target.isConnected)return;
      if(!rows.length){target.textContent="暂无可用会话。请在来源中选择会话并指定需要回看的日期。";return}
      target.innerHTML=choice("sourceId","已授权会话",{"":"请选择",...Object.fromEntries(rows.map(s=>
        [s.source_id,(providers[s.provider]||s.provider)+" · "+s.name+" · "+s.account_key.slice(0,8)]))},"")+
        '<div id="evidenceOptions"></div>';
      $("f-sourceId").onchange=()=>safely(async()=>{
        const sid=value("sourceId"), options=$("evidenceOptions");
        options.innerHTML="";
        if(!sid)return;
        const {messages}=await api("sources/"+sid+"/messages");
        if(!options.isConnected||sid!==value("sourceId"))return;
        if(!messages.length){options.textContent="该会话没有留存的消息。";return}
        options.innerHTML=choice("messageId","最近 100 条留存消息",{"":"请选择",...Object.fromEntries(messages.map(m=>
          [m.event_id,m.sent_at+" · "+(m.is_self?"我":m.sender)+" · "+m.body.slice(0,52)]))},"")+
          '<p id="messageText" class="note"></p><button id="confirmLink" disabled>确认关联这条消息</button>';
        $("f-messageId").onchange=()=>{
          const chosen=messages.find(m=>m.event_id===value("messageId"));
          $("messageText").textContent=chosen?.body||"";
          $("confirmLink").disabled=!chosen;
        };
        on("confirmLink",()=>mutation("evidence",{source_id:sid,event_id:value("messageId"),confirm:true}));
      });
    });
  }
  function refreshSummary(t) {
    if(!$("requirements"))return;
    $("requirements").innerHTML=`<strong>${esc(t.title)}</strong>
      ${t.detail?`<p>${esc(t.detail)}</p>`:""}
      ${t.notes?`<p>验收标准　${esc(t.notes)}</p>`:""}
      ${t.deadline?`<p>截止　${esc(t.deadline)}</p>`:""}`;
  }
  async function extend(t,files,evidence,mutation,flush){
    const base="tasks/"+t.task_uuid+"/";
    const [{deliveries},history,{targets}]=await Promise.all([
      api(base+"deliveries"),api(base+"handoffs"),api("handoff-targets")
    ]);
    if(active!==t.task_uuid&&String(active)!==String(t.id))return;
    const attention=deliveries.some(r=>r.state==="candidate")&&["pending","required"].includes(t.delivery_status);
    if(attention||t.delivery_status==="pending"){
      $("taskMore").open=true;
      $("attention").textContent=attention?"待核实交付":"待交付";
    }
    const unavailable=history.unavailable||evidence.some(e=>e.enabled===false);
    const locked=unavailable||history.local_only;
    const allowFiles=!unavailable&&history.allow_files;
    const options=targets.filter(a=>!locked||a.trust==="local");
    const preferred=options.find(a=>a.id==="codex_desktop"&&a.available)||options.find(a=>a.trust==="local"&&a.available);
    const canStart=!unavailable&&!archive(t)&&t.status!=="done"&&t.decision==="accepted";
    $("run").disabled=locked;
    $("personalFields").innerHTML=`<section><h3>交付</h3>
      <div class="flex"><span class="tag">${delivery[t.delivery_status]}</span>
      ${["none","required","pending"].includes(t.delivery_status)?`<button id="toggleDelivery">${t.delivery_status==="none"?"设为需要交付":"改为自用"}</button>`:""}
      ${["pending","required"].includes(t.delivery_status)?'<button id="confirmDelivery">我已交付</button>':""}</div>
      ${deliveries.map(r=>`<div class="note">${esc(delivery[r.state])} · ${esc(r.reason)} · ${esc(r.sent_at||r.created_at)}
      ${r.body?`<p>${esc(r.body)}</p>`:""}${r.state==="candidate"&&["pending","required"].includes(t.delivery_status)?`<button data-decision="confirm" data-event="${r.id}">确认交付</button> <button data-decision="dismiss" data-event="${r.id}">忽略</button>`:
        ["delivered","confirmed"].includes(r.state)&&t.delivery_status===r.state?`<button data-decision="undo" data-event="${r.id}">撤销交付</button>`:""}</div>`).join("")}
      ${t.exam_review?`<button data-task="${t.kind==="exam"?t.exam_review.review:t.exam_review.exam}">查看关联${t.kind==="exam"?"复习任务":"考试"}</button>`:
        t.kind==="exam"?'<button id="examReview">创建独立复习任务</button>':""}</section>
      ${t.source_platform in providers||t.source_platform==="manual"?'<details id="linkEvidence"><summary>手动关联原消息</summary><div id="pickMessage"></div></details>':""}
      `;
    $("handoff").innerHTML=`<div id="archiveRole"></div>
      <p class="note" id="workspacePath">${esc(history.workspace||"关联会话已停用，请先核对采集范围。")}</p>
      <div class="flex" id="mainHandoff">
        ${canStart?choice("target","交接目标",Object.fromEntries(options.map(a=>[a.id,
          a.label+" · "+(a.trust==="local"?"本地":"外部")+(a.available?"":" · 未检测到")])),preferred?.id)+
          '<button class="primary" id="newThread">开始交接</button>':""}
        <button id="openMaterials" ${unavailable?"disabled":""}>打开工作区</button>
      </div>
      ${history.local_only?"<p>来源仅允许本地处理，可打开目录或复制指令。</p>":""}
      <p class="muted" id="targetHint" aria-live="polite"></p>
      <details id="materials"><summary>交接材料与上下文 · ${files.length} 个附件</summary>
      <p class="muted">仅复制所选材料到独立交接目录。请将成果保存到 outputs。</p>
      <div class="by-requirements" id="requirements"></div>
      ${evidence.map(e=>check("evidence",e.event_id,(e.sender||"本人")+" · "+e.fragment.slice(0,88),true)).join("")}
      ${allowFiles?files.map(f=>check("file",f.digest,f.workspace_name||f.name,true)).join(""):"<p>此来源不允许带入附件。</p>"}
      ${evidence.flatMap(e=>JSON.parse(e.payload||"{}").files||[]).filter(f=>!f.digest).map(f=>`<p class="muted">${esc(f.name)} 未核验，请手选文件。</p>`).join("")}
      <label>添加本地材料<input type="file" id="upload"></label>
      ${evidence.length&&!locked?'<details id="moreMessages"><summary>选择其他上下文</summary><div id="contextItems"></div></details>':""}
      </details><div id="handoffResult"></div>`;
    function showTarget(){
      const a=options.find(a=>a.id===value("target"));
      $("targetHint").textContent=a.hint;
      $("newThread").disabled=!a.available;
      $("newThread").textContent=a.trust==="local"?a.id==="folder"?"打开交接目录":"复制交接指令":"交给 "+a.label;
    }
    if(canStart){
      $("f-target").onchange=showTarget;
      showTarget();
    }
    refreshSummary(t);
    function choosePrimary(){
      const ids=checks("identity"), current=roles.filter(r=>ids.includes(r.role_id));
      const prior=$("f-primary")?.value||t.primary_role;
      $("archiveRole").innerHTML=t.source_platform!=="course"&&current.length>1?
        choice("primary","主归档身份",{"":"请选择",...Object.fromEntries(current.map(r=>[r.role_id,r.name]))},prior):"";
    }
    $("taskRoles").onchange=choosePrimary;
    choosePrimary();
    async function launch(h,op){
      await flush();
      const r=await api(base+"handoffs/"+h.run_id+"/"+op,"POST",{expected_revision:t.revision});
      if(!$("handoffResult")||active!==t.task_uuid&&String(active)!==String(t.id))return;
      let message=r.error||"";
      if(r.fallback==="folder")message+=" 已改为打开交接目录。";
      if(r.clipboard_ready){
        try {
          if(!r.copied)await navigator.clipboard.writeText(r.clipboard_text);
          message+=" 已复制目录、材料清单和指令。";
        } catch {
          const area=document.createElement("textarea");
          area.readOnly=true;area.value=r.clipboard_text;$("handoffResult").append(area);area.select();
          message+=" 请手动复制下方已选中的指令。";
        }
      }
      $("handoffStatus").textContent=message||(r.opened?"已请求打开交接目标。":"未能启动，请复制指令并打开交接目录。");
    }
    function fallback(h){
      $("workspacePath").textContent=h.workspace;
      $("handoffResult").innerHTML=`<p class="note">${esc(h.path)}</p><p id="handoffStatus" role="status"></p>
        <div class="flex"><button id="copyInstruction">复制指令</button><button id="openSnapshot">打开交接目录</button></div>`;
      on("copyInstruction",()=>launch(h,"clipboard"));
      on("openSnapshot",()=>launch(h,"folder"));
    }
    evidencePicker(t,mutation);
    if(history.handoffs.length&&!unavailable)fallback(history.handoffs[0]);
    on("toggleDelivery",()=>mutation("delivery",{required:t.delivery_status==="none"}));
    on("confirmDelivery",()=>mutation("deliveries",{action:"confirm"}));
    on("examReview",()=>mutation("exam-review",{}));
    $("personalFields").querySelectorAll("[data-decision]").forEach(b=>b.onclick=()=>safely(()=>mutation("deliveries",{action:b.dataset.decision,id:Number(b.dataset.event)}),b));
    $("upload").onchange=e=>safely(async()=>{
      const file=e.target.files[0];
      if(!file)return;
      await flush();
      const updated=await upload(file,t);
      if(!e.target.isConnected || !$("drawer").open)return;
      Object.assign(t,updated);
      await load();
      if(!e.target.isConnected || !$("drawer").open)return;
      await detail(t.task_uuid);
      if(!$("materials"))return;
      $("materials").open=true;
      $("handoff")?.scrollIntoView({block:"start"});
    });
    if($("moreMessages"))$("moreMessages").ontoggle=()=>safely(async()=>{
      if(!$("moreMessages").open||$("contextItems").childElementCount)return;
      const target=$("contextItems");
      const {context}=await api(base+"context");
      target.innerHTML=context.map(m=>check("context",m.event_id,m.sent_at+" · "+m.sender+" · "+m.body.slice(0,160))).join("")||"<p>没有可选上下文</p>";
    });
    on("newThread",async()=>{
      await flush();
      const primary_role=$("f-primary")?value("primary"):"";
      if($("f-primary")&&!primary_role)throw Error("请先选择主归档身份");
      const h=await api(base+"handoffs","POST",{expected_revision:t.revision,primary_role,target:value("target"),
        files:checks("file"),evidence:checks("evidence"),context:checks("context")});
      fallback(h);
      await launch(h,"open");
      await progress();
    });
  }
  return {presets,bindPresets,refreshSummary,init,filter,badges,delivery,sources,manageRoles,extend,roleChecks,checks};
})();

function dashboard() {
  const show = view==="today" && !!campus.data;
  $("hero").hidden=$("byWeek").hidden=$("byProgress").hidden=!show;
  if(!show)return;
  const data=campus.data;
  const hour=Number(new Intl.DateTimeFormat("en-GB",{hour:"2-digit",timeZone:"Asia/Shanghai"}).format(new Date()));
  const pending=tasks.filter(group).length;
  const undated=tasks.filter(t=>!archive(t)&&!group(t)&&!t.deadline&&!t.starts_at&&!t.scheduled_date).length;
  const done=tasks.filter(completedToday).length;
  const lesson=data.current || data.next;
  const term=data.week>0&&data.week<54?"第 "+data.week+" 教学周":data.termStart?"学期外":"设置学期";
  const date=new Date(data.today+"T12:00:00");
  const label=`${date.getMonth()+1} 月 ${date.getDate()} 日　星期${"日一二三四五六"[date.getDay()]}`;
  $("hero").innerHTML=`<div>${esc(label)}　/　${term}　·　北京时间</div>
    <h2>${hour<6?"凌晨":hour<12?"上午":hour<18?"下午":"晚上"}好，今天有 ${pending} 项待办</h2>
    <button data-view="schedule">${lesson?`${data.current?"正在上课":"下一节"}　<b>${lesson.day===data.today?"":esc(lesson.day.slice(5))+"　"}${esc(lesson.start)}</b>　${esc(lesson.name)}　·　${esc(lesson.room||"教室待定")}`:"查看我的课表　→"}</button>`;
  $("byProgress").innerHTML=`<div class="by-between"><h2>任务清单</h2><small>完成　${done} / ${pending+done}</small></div><progress value="${done}" max="${pending+done||1}"></progress>
    ${undated ? `<button id="showUnscheduled">另有 ${undated} 项未排期，查看全部任务 →</button>` : ""}`;
  const day=new Date(data.today+"T12:00:00"), monday=new Date(day);
  monday.setDate(day.getDate()-(day.getDay()+6)%7);
  const dates=Array.from({length:7},(_,i)=>dateKey(new Date(monday.getFullYear(),monday.getMonth(),monday.getDate()+i)));
  const selected=dates.includes(selectedDay)?selectedDay:data.today;
  const lessons=data.events.filter(x=>x.day===selected).sort((a,b)=>a.start.localeCompare(b.start));
  $("byWeek").innerHTML=`<div class="by-between"><h2>课程日程</h2><button data-view="schedule">查看周课表　→</button></div>
    <div class="by-dates">${dates.map((d,i)=>`<button data-day="${d}" aria-pressed="${d===selected}">${"一二三四五六日"[i]}<b>${Number(d.slice(-2))}</b></button>`).join("")}</div>
    ${lessons.map(x=>`<button class="by-lesson" data-slot-id="${esc(x.slot_id)}"><time>${esc(x.start)}<br>${esc(x.end)}</time><span><b>${esc(x.name)}</b><br>${esc(x.room||"教室待定")}</span></button>`).join("")||'<p class="muted">'+(data.termStart?"当天没有排课":"设置开学日期后查看课程")+"</p>"}`;
  $("byWeek").querySelectorAll("[data-slot-id]").forEach(b=>b.onclick=()=>campus.showClass(b.dataset.slotId));
}
