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
  let started = false;
  function init(data) {
    if(!started){
      started=true;
      on("pasteWechat",pasteWechat);
      on("homeImport",importWechat);
      on("homeSetup",setup);
      on("dismissSetup",async()=>{
        const result=await api("setup/engine","POST",{dismiss_onboarding:true});
        if(result.saved===false)throw Error(result.error);
        $("introCard").hidden=true;
      });
      if(!tasks.length){
        safely(async()=>{
          const state=await api("setup/status");
          $("introCard").hidden=!state.needs_onboarding||tasks.length>0;
        });
      }
    }
    if(tasks.length)$("introCard").hidden=true;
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
      <p class="flex"><button id="sourceSetup">配置向导</button><button id="importWechat" class="primary">导入微信导出记录（无需配置服务）</button></p>
      ${Object.values(school.platforms).filter(p=>p.state==="expired").map(p=>`<p class="note">${esc(p.label)}登录已过期，请到课程平台重新扫码。</p>`).join("")}
      <h2>校园与个人资料</h2><div class="by-grid">${Object.entries(school.platforms).map(([key,p])=>`<button class="panel by-provider" data-site="${key}"><strong>${esc(p.label)}　→</strong><span>${p.connected?"已保存登录":"扫码连接"}</span><small>${esc(p.message)}</small></button>`).join("")}
      <button id="zhihu" class="panel by-provider"><strong>知乎　→</strong><span>导入链接、摘录和补充要求</span><small>可手选本地材料</small></button></div><h2>会话规则</h2>`);
    safely(systemSettings);
    on("zhihu",importArticle);
    on("importWechat",importWechat);
    on("sourceSetup",setup);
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
    const loading=$("detail").firstElementChild;
    const current=()=>$("drawer").open && loading.isConnected;
    let data;
    try { data=await api(route); }
    catch (err) {
      if(!current())return;
      const d=err.diagnosis;
      $("detail").innerHTML=`<h3>${esc(d?.title||"无法读取会话目录")}</h3>
        <p>${esc(d?.detail||err.message)}</p><p class="muted">${esc(d?.action_hint||"请检查本机连接和当前登录账号。")}</p>
        <button id="retryDir">重试</button>
        ${key==="wechat"?'<button id="importWechatHere" class="primary">导入微信导出记录（无需配置服务）</button>':""}`;
      on("retryDir",()=>directory(key));
      on("importWechatHere",importWechat);
      return;
    }
    if(!current())return;
    const items=data.conversations, selected=new Set();
    panel(providers[key]+" · 选择会话",`<p class="muted">${data.blocked?"已停用":data.connected?"已连接":"尚未连接"} · 账号 ${esc(data.account_key.slice(0,8))} · 可见 ${data.visible} 个会话</p>`+
      (key==="wechat" && data.mode==="selected" && !items.some(x=>x.enabled)?
        '<p class="note">已连接，当前启用 0 个会话。默认不采集，请勾选需要的会话后点击「保存采集范围」。</p>':"")+
      (data.needs_restart?'<p class="note">微信服务版本较旧，请更新并重启以识别引用和文件。</p>':"")+
      (data.mode==="all"?'<p class="note">当前默认采集所有未排除的会话。可在高级设置中修改范围。</p>':"")+
      presets()+'<details id="advancedScope"><summary>高级设置（按需展开）</summary>'+
      choice("scope","采集范围",{selected:"仅选中的会话",all:"默认采集，手动排除"},data.mode)+
      check("strict",1,"严格模式 · 停用无法预先筛选的批量接口",data.strict)+
      (data.blocked?'<p>此来源为批量接口，严格模式下已停用。</p>':"")+
      (data.legacy.length?`<details><summary>核对旧名单 · 不自动启用</summary><p>${esc(data.legacy.join("、"))}</p></details>`:"")+
      '</details><div class="flex">'+input("query","搜索名称或 ID")+choice("kind","会话类型",{all:"全部",group:"群聊",private:"私聊"},"all")+
      '</div><div class="by-between"><button id="selectPage">全选搜索结果</button><span id="picked"></span><button id="clearPage">清空选择</button></div><div id="directory"></div>'+
      (key==="wechat"?choice("lookback","首次回看 · 仅限本次勾选的会话",{"0":"不回看","7":"最近 7 天","14":"最近 14 天","30":"最近 30 天"},"0")+
        '<small id="lookbackRange"></small>':"")+
      '<details id="batchOptions"><summary>高级批量操作与回看</summary>'+
      choice("operation","批量操作",{on:"启用",focus:"重点关注",normal:"普通关注",paused:"暂停",excluded:"排除",off:"取消选择",retain:"仅更新设置"},"normal")+
      '<details><summary>默认身份、模型和材料</summary>'+check("replace",1,"更新所选会话的默认身份（可清空）")+
      '<div class="by-chips">'+roleChecks()+'</div>'+choice("model","模型",{"":"保持原设置",configured:"已配置模型",local:"仅本机"},"")+
      choice("files","附件权限",{"":"保持原设置",yes:"允许关联",no:"禁止关联"},"")+input("days","保留天数（空白不改）")+'</details>'+
      '<details><summary>指定历史回看范围</summary><div class="flex">'+input("from","开始日期")+input("to","结束日期")+
      '</div></details></details><p class="muted">仅勾选要更改的会话。新启用从现在开始，不填日期不回看。下次巡检生效。</p><button class="primary" id="applyScope">保存采集范围</button>');
    bindPresets(true);
    $("f-from").type=$("f-to").type="date";
    if(key==="wechat"){
      $("f-lookback").onchange=()=>{
        const days=Number(value("lookback")), today=new Date(), start=new Date(today);
        start.setDate(today.getDate()-days+1);
        $("f-from").value=days?dateKey(start):"";
        $("f-to").value=days?dateKey(today):"";
        $("lookbackRange").textContent=days?value("from")+" 至 "+value("to"):"";
      };
      $("f-from").oninput=$("f-to").oninput=()=>{
        if(!value("from")&&!value("to")){
          $("f-lookback").value="0";
          $("lookbackRange").textContent="";
          return;
        }
        $("f-lookback").selectedIndex=-1;
        $("lookbackRange").textContent="使用下方自定义日期";
      };
    }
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
      if(history[0]&&!selected.size)throw Error("请先勾选要回看的会话");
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
      $("drawer").close();await load();toast("已保存采集范围，可立即同步或等待下次巡检");
    });
  }

  const engineChoice=(def="auto")=>choice("extractEngine","提炼方式",{
    auto:"使用已配置引擎（未配 AI 时用内置规则；云端 AI 会收到消息正文）",
    rules:"仅用内置规则 · 只在本机处理"
  },def);
  function pasteWechat(){
    panel("粘贴消息提炼",choice("platform","来源平台",{...providers,manual:"手动"},"wechat")+
      input("chatName","群名（可选）")+
      '<button id="readClipboard">读取剪贴板</button>'+input("rawText","粘贴聊天记录或通知","",true)+
      check("selfList","yes","这是本人清单，按条目在本机拆分")+engineChoice()+
      '<button class="primary" id="previewPaste">开始提炼预览</button><div id="extractResult" aria-live="polite"></div>');
    const text=$("f-rawText");
    text.rows=7;
    text.focus();
    text.placeholder="例如：请在周五 18:00 前提交实验报告";
    on("readClipboard",async()=>{
      try { text.value=await navigator.clipboard.readText(); }
      catch { throw Error("无法读取剪贴板，请直接粘贴到文本框"); }
      text.dispatchEvent(new Event("input",{bubbles:true}));
    });
    invalidatePreview();
    on("previewPaste",async()=>{
      if(!value("rawText"))throw Error("请先粘贴通知");
      await preview("imports/paste/",{expected_revision:0,raw_text:value("rawText"),source_platform:value("platform"),
        chat_name:value("chatName"),self_list:checks("selfList").length>0,engine:value("extractEngine")});
    });
  }
  function invalidatePreview(){
    const form=$("detail");
    form.querySelectorAll("input,textarea,select").forEach(field=>field.oninput=()=>{
      const result=$("extractResult");
      if(result)result.replaceChildren();
    });
  }
  async function preview(base,body){
    const result=$("extractResult"), pending=document.createElement("p");
    pending.textContent="正在提炼，请稍候…";
    result.replaceChildren(pending);
    let data;
    try { data=await api(base?base+"preview":"imports/wechat","POST",base?body:{...body,mode:"extract_preview"}); }
    catch(error){pending.remove();throw error;}
    if(!pending.isConnected||!$("drawer").open)return;
    const engines={
      rules:"内置规则",
      llm:"AI 模型",
      llm_failed:"AI 提炼失败（未改用规则）",
      rules_fallback:"AI 未能处理这批消息，已改用内置规则",
    };
    const fileNote=data.files_scanned?'已扫描 '+data.files_scanned+' 个文件 · ':'';
    const partialWarn=data.engine_used!=="llm_failed"&&(data.llm_failed_count||data.fallback_reason)
      ? ' · 注意：'+(data.llm_failed_count?data.llm_failed_count+' 个文件 AI 提炼失败':'部分 AI 提炼失败')+
        (data.fallback_reason?'（'+esc(data.fallback_reason)+'）':'')+'（未改用规则）'
      : '';
    const statusText=data.engine_used==="llm_failed"
      ? (engines.llm_failed+(data.fallback_reason?'（'+esc(data.fallback_reason)+'）':'')+' · 请检查 AI 配置后重试，或手动切换为「仅用内置规则」')
      : ((engines[data.engine_used]||esc(data.engine_used))+' · '+fileNote+'解析 '+data.messages_parsed+' 条消息 · '+
        (data.items.length?data.items.length+' 项待确认':'未发现可执行事项，可修改原文再试')+partialWarn);
    result.innerHTML='<p class="note">'+statusText+'</p>'+
      (data.attachments?.length?'<p>附件 · '+data.attachments.map(a=>esc(a.name)).join("、")+'（仅关联消息中提到的附件，不广播无关图片）</p>':'')+
      data.items.map((item,i)=>'<article class="panel extract-item">'+check("candidate",String(i),"加入第 "+(i+1)+" 项",true)+
        input("title"+i,"标题",item.title)+input("due"+i,"截止时间（可留空）",item.deadline)+
        choice("priority"+i,"优先级",{high:"高",normal:"普通",low:"低"},item.priority)+
        '<p class="muted">'+(item.chat_name?esc(item.chat_name)+' · ':'')+esc(item.sender)+' · '+esc(item.sent_at)+
        (item.matched_attachments?.length?' · 附件：'+esc(item.matched_attachments.join("、")):'')+
        '<br>'+esc(item.quote.slice(0,250))+'</p></article>').join("")+
      (data.items.length?'<button id="commitPaste" class="primary">确认加入待办</button>':'');
    result.scrollIntoView({block:"start"});
    on("commitPaste",async()=>{
      const items=checks("candidate").map(i=>({...data.items[i],title:value("title"+i),deadline:value("due"+i),priority:value("priority"+i)}));
      if(!items.length||items.some(x=>!x.title))throw Error("请勾选待办并填写标题");
      const button=$("commitPaste");
      const saved=await api(base?base+"commit":"imports/wechat","POST",{...body,items,source_revision:data.source_revision,
        source_id:data.source_id,input_hash:data.input_hash,...(base?{}:{mode:"extract_commit",file_hash:data.file_hash,
        ...(typeof data.preview_count==="number"?{preview_count:data.preview_count}:{}),
        ...(data.folder_hash?{folder_hash:data.folder_hash}:{})})});
      if(button.isConnected&&$("drawer").open)$("drawer").close();
      await load();
      toast("新增 "+saved.added_count+" 项待办，重复项已跳过。可在全部任务中查看。");
    });
  }
  async function setup(){
    panel("配置向导",'<p id="setupLoading">正在检查本机状态…</p>');
    const marker=$("setupLoading"), state=await api("setup/status"), d=state.wechat_diagnosis;
    if(!marker.isConnected||!$("drawer").open)return;
    const source=state.wechat_source;
    const snapshot=mode=>mode==="native"||mode==="bundled"||mode==="live";
    const savedMode=snapshot(d.reader_mode)?d.reader_mode:source.mode==="http"?"http":"manual";
    // The bundled wechat-cli helper can decode the running WeChat automatically.
    // Prefer that for the old plaintext-snapshot modes; keep explicit HTTP as-is.
    const initial=source.live_reader_available&&(savedMode==="bundled"||savedMode==="native")?"live":savedMode;
    const option=(value,label)=>'<option value="'+value+'" '+(value===initial?'selected':'')+'>'+esc(label)+'</option>';
    let modeOptions=option("manual","零配置 · 粘贴或导出，立即可用");
    if(source.live_reader_available||initial==="live")modeOptions+=option("live","自动读取并解密 · 随包微信只读组件（推荐）");
    let advancedOptions="";
    if(source.bundled_cli_available||initial==="bundled")advancedOptions+=option("bundled","高级 · 读取已解密的明文快照（随包 wechat-cli）");
    advancedOptions+=option("native","高级 · 读取已解密的明文快照（内置 Python 引擎）")+
      option("http","高级 · 外部 wechat-cli 服务（本机 HTTP）");
    const readerSelect='<label>接入方式<select id="f-readerMode">'+modeOptions+
      (advancedOptions?'<optgroup label="高级模式（通常无需选择）">'+advancedOptions+'</optgroup>':'')+'</select></label>';
    const liveHead=source.live_reader_available||source.bundled_cli_available;
    panel("配置向导",'<h3>① 微信数据接入</h3><strong>'+(liveHead?'随包微信只读组件 ✓ 已就绪':'内置微信只读引擎 ✓ 已就绪')+'</strong>'+
      '<p id="sourceStatus" class="muted"></p>'+
      readerSelect+
      (source.live_reader_available?'<p id="liveRecommend" class="note" hidden>可直接自动读取并解密正在运行的微信，无需准备明文库。<button type="button" id="useLiveReader">改用自动读取</button></p>':'')+
      '<div id="manualSource"><p>粘贴或导入不会改变已保存的采集范围。</p>'+
      '<div class="flex"><button id="setupPaste">粘贴通知</button><button id="setupImport">导入微信记录</button></div></div>'+
      '<div id="nativeSource"><p id="plainNote">高级明文快照模式：只读取已解密的明文 SQLite 快照，不会自动解密微信原库；要直接读取正在运行的微信，请选择「自动读取并解密」。</p>'+
      '<p id="liveNote" hidden>使用随包微信只读组件（wechat-cli 内核）自动定位正在运行的 PC 微信，读取数据库密钥并生成私有只读解密副本；不注入、不 Hook、不回写原库、不发送消息。无需手工准备明文库。</p>'+
      '<details id="wechatSourceAdvanced"><summary id="wechatSourceAdvancedSummary">高级选项（目录 / 账号 / 附件）</summary>'+
      '<label><span id="wechatDataDirLabel">微信数据目录（留空自动检测）</span><input id="f-wechatDataDir" value=""></label>'+
      input("wechatSelf","账号标识（可选，未配置时自动识别）")+
      input("wechatMedia","附件目录（可选，包含 msg 的账号目录）")+
      '<div id="sourceReuse">'+check("resetSource",1,"清除已保存的账号标识和附件目录，仅使用本次填写值")+'</div></details></div>'+
      '<div id="httpSource">'+input("wechatUrl","回环服务地址（留空沿用，默认 http://127.0.0.1:5200）")+'</div>'+
      '<div id="sourceActions"><button id="testWechat">检测连接</button> <button id="saveWechat" class="primary">保存数据源</button></div>'+
      '<p id="sourceResult" role="status"></p>'+
      '<h3>② 选择需要关注的会话</h3><p>默认不采集。保存数据源后，勾选会话并按需设置首次回看。</p>'+
      '<button id="setupConnect">选择微信会话</button>'+
      '<h3>③ 选择智能提炼引擎</h3><p>当前 · '+esc(state.provider_label)+' '+esc(state.model)+' '+esc(state.api_key_masked)+'</p>'+
      '<div class="by-grid" id="engineCards">'+
      [["rules","内置本地规则","免费离线 · 仅清单与手动规则"],["cloud","云端 AI","推荐 · 自动巡检与批量提炼"],["local","本机 AI","推荐 · 本地隐私 Ollama / LM Studio"]].map(([id,title,hint])=>
        '<button class="panel by-provider" data-engine="'+id+'"><strong>'+title+'</strong><small>'+hint+'</small></button>').join("")+
      '</div><div id="engineFields"></div><div class="flex"><button id="testEngine">测试连接</button>'+
      '<button id="saveEngine" class="primary">保存并启用</button></div><p role="status" id="engineResult"></p>');
    on("setupPaste",pasteWechat);
    on("setupImport",importWechat);
    on("setupConnect",()=>directory("wechat"));
    const reader=$("f-readerMode"), connect=$("setupConnect"), result=$("sourceResult");
    let saved=d, savedSource=source, dirty=false, checking=false;
    function summary(report){
      return report.title+" · "+(report.db_count??0)+" 个库"+
        (report.snapshot_updated_at?" · 快照 "+new Date(report.snapshot_updated_at).toLocaleString():"")+
        " · "+report.action_hint;
    }
    function showSource(){
      $("sourceStatus").textContent="当前数据源 · "+summary(saved);
      const liveMode=reader.value==="live";
      $("nativeSource").hidden=!snapshot(reader.value);
      $("plainNote").hidden=liveMode;
      $("liveNote").hidden=!liveMode;
      const label=$("wechatDataDirLabel");
      if(label)label.textContent=liveMode?"微信数据目录（留空自动检测）":
        ("明文库目录"+(savedSource.has_data_dir?"（已配置，留空沿用）":""));
      $("f-wechatDataDir").placeholder=liveMode?"留空自动检测（通常无需填写）":
        (savedSource.has_data_dir?"已配置，留空沿用":"");
      $("wechatSourceAdvancedSummary").textContent=liveMode?"高级选项（手动指定数据目录 / 账号 / 附件）":
        "高级选项（明文库目录 / 账号 / 附件）";
      const rec=$("liveRecommend");
      if(rec)rec.hidden=!source.live_reader_available||liveMode;
      for(const kind of ["manual","http"])$(kind+"Source").hidden=reader.value!==kind;
      $("sourceActions").hidden=reader.value==="manual";
      $("sourceReuse").hidden=!(savedSource.has_self_wxid||savedSource.has_media_dir);
      connect.disabled=checking||saved.code!=="ready"||
        (reader.value!=="manual"&&(dirty||reader.value!==saved.reader_mode));
    }
    reader.onchange=()=>{
      result.textContent="";
      $("wechatSourceAdvanced").open=reader.value!=="live";
      showSource();
    };
    on("useLiveReader",()=>{
      reader.value="live";
      $("wechatSourceAdvanced").open=false;
      result.textContent="";
      showSource();
    });
    const inputs=[...$("detail").querySelectorAll("#nativeSource input,#httpSource input")];
    inputs.forEach(field=>field.oninput=()=>{dirty=true;result.textContent="";showSource()});
    async function probe(save){
      if(checking)return;
      const draft={reader_mode:reader.value};
      if(snapshot(reader.value)){
        if(checks("resetSource").length){draft.wechat_self_wxid="";draft.wechat_media_dir=""}
        if(value("wechatDataDir"))draft.wechat_data_dir=value("wechatDataDir");
        if(value("wechatSelf"))draft.wechat_self_wxid=value("wechatSelf");
        if(value("wechatMedia"))draft.wechat_media_dir=value("wechatMedia");
      }else if(value("wechatUrl"))draft.wechat_db_url=value("wechatUrl");
      checking=true;
      for(const field of [reader,...inputs])field.disabled=true;
      result.textContent="正在检查本机数据源…";
      showSource();
      try {
        const res=await api("setup/"+(save?"wechat-source":"test-wechat"),"POST",draft);
        if(!result.isConnected)return;
        if(save){
          saved=res.wechat_diagnosis;savedSource=res.wechat_source;dirty=false;
          inputs.forEach(field=>{if(field.type==="checkbox")field.checked=false;else field.value=""});
          $("f-wechatDataDir").placeholder=savedSource.has_data_dir?"已配置，留空沿用":"";
        }
        result.textContent=(save?"已保存 · ":"检测结果（未保存） · ")+summary(res.wechat_diagnosis);
      }catch(err){
        result.textContent=err.diagnosis?summary(err.diagnosis):err.message;
      }finally{
        checking=false;
        for(const field of [reader,...inputs])field.disabled=false;
        if(result.isConnected)showSource();
      }
    }
    on("testWechat",()=>probe(false));
    on("saveWechat",()=>probe(true));
    $("wechatSourceAdvanced").open=reader.value!=="live";
    showSource();
    const cards=[...$("engineCards").children], fields=$("engineFields"), feedback=$("engineResult");
    const local=[{id:"ollama",label:"Ollama",backend:"ollama",base_url:"http://127.0.0.1:11434"},
      {id:"local_openai",label:"LM Studio",backend:"local_openai",base_url:"http://127.0.0.1:1234/v1"}];
    let backend, keep=false, generation=0, availableModels=[];
    function changed(){generation++;feedback.textContent="";}
    function modelFailed(message){
      availableModels=[];
      if($("f-model")){
        $("f-model").innerHTML='<option value="">请先点击「获取模型」</option>';
        $("f-model").disabled=true;
      }
      if($("modelResult"))$("modelResult").textContent=message||"";
    }
    function select(kind){
      changed();
      cards.forEach(b=>b.setAttribute("aria-pressed",String(kind===b.dataset.engine)));
      backend="rules";
      if(kind==="rules"){
        fields.innerHTML="<p>免费离线、无需安装模型。自动巡检仅处理本人明确清单（会跳过普通聊天）；如需从普通群聊自动巡检或批量提炼，请配置云端 AI 或本机 AI。粘贴通知与导出导入仍可手动选择内置规则。</p>";
        return;
      }
      const list=kind==="cloud"?state.templates:local;
      fields.innerHTML=(kind==="cloud"?"<p>允许使用云端的来源会发送消息正文，可能产生费用。仅本机来源不会外发。</p>":"")+
        choice("template","服务商",Object.fromEntries(list.map(t=>[t.id,t.label])),state.template_id||(state.backend==="openai_compatible"?"gateway":state.backend))+
        '<div id="modelFields"></div>';
      let active=false;
      function fill(){
        changed();
        const t=list.find(x=>x.id===value("template"));
        backend=t.backend;
        active=backend===state.backend&&(state.template_id===t.id||kind==="local"||(!state.template_id&&t.id==="gateway"));
        keep=active?state.has_api_key:!!state.saved_templates?.includes(t.id);
        availableModels=[];
        $("modelFields").innerHTML=input("url","接口地址",active&&!state.template_id?"":t.base_url)+
          '<label>模型（只能从获取结果选择）<select id="f-model" disabled><option value="">请先点击「获取模型」</option></select></label>'+
          '<div class="flex"><button type="button" id="fetchModels">获取模型</button></div>'+
          '<p class="muted" id="modelResult" role="status"></p>'+
          (backend==="ollama"?"":'<label>API Key '+(keep?"（留空保留原密钥）":kind==="local"?"（可选）":"")+
            '<input id="f-secret" type="password" autocomplete="off"></label>');
        $("f-url").placeholder=active?"留空沿用当前地址":"填写服务商提供的 HTTP/HTTPS 接口地址";
        $("f-url").oninput=()=>{
          keep=false;
          if($("f-secret")){
            $("f-secret").value="";
            $("f-secret").placeholder="更换地址后请重新填写 API Key";
          }
          modelFailed("接口地址已变化，请重新点击「获取模型」。");
        };
        const secret=$("f-secret");
        if(secret)secret.oninput=()=>{if(secret.value)keep=false;modelFailed("API Key 已变化，请重新点击「获取模型」。");};
        on("fetchModels",async()=>{
          const tName=value("template"), t=list.find(x=>x.id===tName);
          const url=value("url")||t.base_url;
          if(!url&&!(active&&!state.template_id)){modelFailed("请先填写接口地址，再点击「获取模型」。");return;}
          const keyText=secret?value("secret"):"";
          if(["deepseek","openai_compatible"].includes(backend)&&!keyText&&!keep){modelFailed("请先填写 API Key；若已有保存的密钥，请留空保留后再获取模型。");return;}
          const marker=generation;
          const button=$("fetchModels");
          if(button)button.disabled=true;
          $("modelResult").textContent="正在获取模型列表…";
          const payload={backend,api_key:keyText,keep_existing_key:keep};
          if(url)payload.base_url=url;
          try{
            const res=await api("setup/models","POST",payload);
            if(marker!==generation)return;
            const models=(res.models||[]).filter(Boolean);
            if(!res.ok||!models.length){modelFailed((res.error||"未返回可用模型")+" 已保存配置未修改。");return;}
            availableModels=models;
            const sel=$("f-model");
            sel.innerHTML=models.map(m=>'<option value="'+esc(m)+'">'+esc(m)+'</option>').join("");
            sel.disabled=false;
            if(active&&state.model&&models.includes(state.model))sel.value=state.model;
            const kept=active&&state.model&&!models.includes(state.model);
            $("modelResult").textContent=kept?
              "已获取 "+models.length+" 个模型；原模型「"+state.model+"」不在列表中，已切换为「"+sel.value+"」，请核对后保存。":
              "已获取 "+models.length+" 个模型，请选择后测试连接或保存。";
          }catch(err){
            if(marker===generation)modelFailed("获取模型失败："+err.message+"。请按提示修正 API Key 或接口地址后重试。");
          }finally{
            if(button&&button.isConnected)button.disabled=false;
          }
        });
      }
      $("f-template").onchange=fill;
      fill();
    }
    fields.oninput=changed;
    cards.forEach(b=>b.onclick=()=>select(b.dataset.engine));
    select(["deepseek","openai_compatible"].includes(state.backend)?"cloud":local.some(t=>t.id===state.backend)?"local":"rules");
    function draft(){
      if(backend==="rules")return {backend};
      const api_key=$("f-secret")?value("secret"):"";
      const model=$("f-model")?value("model"):"";
      if(!model)throw Error("请先点击「获取模型」，并从返回的列表中选择模型；不支持手动填写模型名称。");
      if(!value("url")&&backend!==state.backend)throw Error("请填写服务地址后再获取模型");
      if(["deepseek","openai_compatible"].includes(backend)&&!api_key&&!keep)throw Error("请填写 API Key");
      return {backend,model,...(value("url")?{base_url:value("url")} : {}),api_key,keep_existing_key:keep};
    }
    on("testEngine",async()=>{
      const body=draft(), id=generation;
      feedback.textContent="正在测试连接…";
      try {const res=await api("setup/test-engine","POST",body);if(id===generation)feedback.textContent=res.message;}
      catch(e){if(id===generation)feedback.textContent=e.message;}
    });
    on("saveEngine",async()=>{
      const result=await api("setup/engine","POST",{...draft(),dismiss_onboarding:true});
      if(result.saved===false)throw Error(result.error);
      $("introCard").hidden=true;
      if(fields.isConnected&&$("drawer").open){$("drawer").close();toast("提炼引擎已保存");}
    });
  }
  function importWechat(){
    panel("微信导出导入",'<p>只导入选中的记录，不启用自动采集。相同内容自动去重。</p>'+
      choice("wechatMode","处理方式",{archive:"仅保存为任务材料（归档）",extract:"从聊天记录提炼多条待办（带预览确认）"},"archive")+
      '<div id="importEngine" hidden>'+engineChoice()+'</div>'+
      choice("importRole","身份（可选）",Object.fromEntries([["","未分类"],...roles.map(r=>[r.role_id,r.name])]),"")+
      '<label>微信导出文件（最大 16 MB）<input type="file" id="wechatFile" accept=".zip,.txt,.md"></label>'+
      '<button class="primary" id="uploadWechat">导入并查看</button>'+
      '<details><summary>按本机文件或目录路径导入</summary>'+input("wechatPath","本机路径")+
      choice("importMode","导入方式",{path:"单个文件",folder_path:"递归扫描导出目录"},"path")+
      '<button id="scanWechat">按路径导入</button></details><div id="extractResult" aria-live="polite"></div>');
    const form=$("wechatFile");
    invalidatePreview();
    $("f-wechatMode").onchange=()=>{
      const extract=value("wechatMode")==="extract";
      $("importEngine").hidden=!extract;
      $("uploadWechat").textContent=extract?"开始提炼预览":"导入并查看";
      $("scanWechat").textContent=extract?"按路径提炼预览":"按路径导入";
    };
    async function submit(byPath){
      const body={expected_revision:0,role:value("importRole")};
      const extract=value("wechatMode")==="extract", engine=value("extractEngine");
      const marker=document.createElement("span");
      $("extractResult").replaceChildren(marker);
      if(byPath){
        if(!value("wechatPath"))throw Error("请填写本机路径");
        body[value("importMode")]=value("wechatPath");
      }else{
        const file=form.files[0];
        if(!file||!/[.](zip|txt|md)$/i.test(file.name))throw Error("请选择 ZIP、TXT 或 Markdown 文件");
        body.name=file.name;
        body.content=await fileContent(file);
      }
      if(!marker.isConnected||!$("drawer").open)return;
      if(extract)return preview("",{...body,engine});
      const result=await api("imports/wechat","POST",body);
      await load();
      if(!$("drawer").open||!form.isConnected)return;
      if(result.imports)panel("微信导出导入",`<p>扫描完成，新增 ${result.imports.length} 项任务，已跳过重复内容。</p>`);
      else {await detail(result.task_id); toast(result.duplicate?"该记录已导入，已打开原任务":"已导入微信记录");}
    }
    on("uploadWechat",()=>submit(false));
    on("scanWechat",()=>submit(true));
  }
  async function fileContent(file){
    if(file.size>16*1024*1024||!file.size)throw Error("请选择 16 MB 以内的非空文件");
    return new Promise((resolve,reject)=>{
      const reader=new FileReader();
      reader.onerror=()=>reject(Error("无法读取文件"));
      reader.onload=()=>resolve(reader.result.split(",")[1]);
      reader.readAsDataURL(file);
    });
  }
  async function upload(file,t) {
    if(!file)return t;
    const content=await fileContent(file);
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
  // The note is a visible, revision-specific marker. Only the dedicated local
  // PATCH receipt authorizes a draft. Typing or importing the marker cannot.
  const aiMarker=/(?:^|\r?\n)【交给 AI · v([1-9]\d*)】$/u;
  function bindDelegation(t,locked,flush){
    const box=$("aiDelegation"), progress=$("progress"), ticket=detailRequest;
    const current=()=>ticket===detailRequest&&box.isConnected&&$("drawer").open;
    const eligible=()=>!locked&&t.status==="todo"&&t.decision==="accepted"&&
      ["none","required"].includes(t.delivery_status)&&!["submitted","graded"].includes(t.submission_status)&&
      (!t.defer_reason||Date.parse((t.deferred_until||"").replace(" ","T"))<=Date.now());
    const activeRun=r=>["queued","running"].includes(r.status)||(r.action==="desktop"&&r.status==="waiting");
    let saving=false;
    function render(){
      if(!current()||saving||!progress.dataset.signature)return;
      // Reuse the drawer's existing response when a run starts or ends.
      const [stale,runs]=JSON.parse(progress.dataset.signature);
      const marker=aiMarker.exec((t.notes||"").trim());
      const attempt=runs.find(r=>r.agent==="beiyang_auto"&&r.input_revision===t.revision);
      const revoke=Number(marker?.[1])===t.revision&&(!attempt||activeRun(attempt));
      const offer=eligible()&&!runs.some(activeRun);
      box.replaceChildren();
      if(stale||(!offer&&!revoke))return;
      const button=document.createElement("button");
      button.type="button";
      button.id=revoke?"aiRevoke":"aiDelegate";
      button.textContent=revoke?"撤回委托":"交给 AI";
      button.setAttribute("aria-describedby","aiDelegationHint");
      const hint=document.createElement("span");
      hint.className="muted";
      hint.id="aiDelegationHint";
      hint.textContent=revoke
        ? attempt?"AI 正在起草，可撤回本次委托。":offer?"已标记本版。后台每 10 分钟核对委托，修改后需重新授权。":"当前无法执行，可撤回本版标记。"
        : (attempt||marker?"如需继续，请重新委托。":"")+
          "Codex 仅使用标题、可共享要求和备注起草，不读取附件或聊天。每 10 分钟检查，每天最多 3 条，草稿由你验收。";
      button.onclick=()=>safely(()=>submit(revoke),button);
      box.append(button,hint);
    }
    async function submit(revoke){
      if(saving||!current())return;
      saving=true;
      try {
        await flush();
        if(!current())return;
        const path="tasks/"+t.task_uuid, revision=t.revision;
        if(!revoke){
          const [policy,{runs}]=await Promise.all([api(path+"/handoffs"),api(path+"/runs")]);
          if(!current())return;
          if(!eligible()||policy.unavailable||policy.local_only||runs.some(activeRun))
            throw Error("当前任务暂不能委托，请核对来源权限和执行进度");
        }
        if(drawerDirty()||revision!==t.revision)throw Error("任务已修改，请保存后重试");
        const original=(t.notes||"").trim(), body=original.replace(aiMarker,"").trim();
        const notes=revoke?body:[body,`【交给 AI · v${revision+1}】`].filter(Boolean).join("\n");
        if(!revoke&&notes===original)throw Error("请先移除备注中的手写委托标记");
        if(notes!==original)await api(path,"PATCH",{expected_revision:revision,notes},
          revoke?null:`beiyang:auto:v1:${t.task_uuid}:${revision+1}`);
        await load();
        if(!current())return;
        if(drawerDirty())throw Error("委托状态已更新。请保留新编辑并刷新任务核对");
        await detail(t.task_uuid);
      } finally {
        saving=false;
        render();
      }
    }
    const watcher=new MutationObserver(render);
    watcher.observe(progress,{attributes:true,attributeFilter:["data-signature"]});
    watcher.observe($("requirements"),{childList:true});
    render();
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
    $("handoff").innerHTML=`<div class="flex" id="aiDelegation"></div><div id="archiveRole"></div>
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
    bindDelegation(t,locked,flush);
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
