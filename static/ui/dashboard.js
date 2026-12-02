

var currentTab = 'dashboard', providers = {}, allModels = {}, toastTimer, chatBusy = false;
var activeModelPath = '', modelTimeout, modelRotating = false;
const pages = {
    work:['工作模式','AGENT WORKSPACE'],
    dashboard:['控制中心 / 总览','SYSTEM OVERVIEW'], chat:['对话终端','COMMUNICATION'],
    stats:['数据统计','TELEMETRY'],config:['系统配置','CONFIGURATION'],plugins:['插件管理','EXTENSIONS'],
    knowledge:['知识库','KNOWLEDGE BASE'],live:['直播管理','BROADCAST'],game:['Minecraft','GAME OPERATIONS'],logs:['事件日志','EVENT LOG']
};
function showToast(message){
    const toast=document.getElementById('toast');
    toast.textContent=String(message||'操作完成'); toast.hidden=false;
    clearTimeout(toastTimer); toastTimer=setTimeout(()=>toast.hidden=true,4500);
}
function escapeHtml(value){return String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
async function apiFetch(url,options){
    const response=await fetch(url,options);
    if(response.status===401){showToast('登录已过期，请重新登录');location.assign('/login');throw new Error('需要重新登录');}
    if(!response.ok){let data={};try{data=await response.json();}catch{}throw new Error(data.error||data.detail||`请求失败 (${response.status})`);}
    return response;
}
function toggleTheme(){
    const soft=document.body.classList.toggle('soft-mode');
    const button=document.querySelector('.theme-toggle');
    button.setAttribute('aria-pressed',String(soft));button.querySelector('span').textContent=soft?'标准深色':'柔光模式';
    document.querySelector('.mobile-tools button')?.setAttribute('aria-pressed',String(soft));
    try{localStorage.setItem('mybot_hud_soft',String(soft));}catch{}
}
function switchTab(tab,button){
    if(!pages[tab])return;
    document.querySelectorAll('.tab-content').forEach(el=>el.classList.toggle('active',el.id==='tab-'+tab));
    document.querySelectorAll('.nav-btn').forEach(el=>{const selected=el.dataset.tab===tab;el.classList.toggle('active',selected);el.setAttribute('aria-current',selected?'page':'false');});
    currentTab=tab;
    document.getElementById('pageTitle').textContent=pages[tab][0];
    document.getElementById('pageEyebrow').textContent=pages[tab][1];
    history.replaceState(null,'','#'+tab);
    viewerCommand('pause',tab!=='dashboard');
    if(tab==='plugins')poll(loadPluginCards);
    if(tab==='stats')poll(loadStats);
    if(tab==='logs')poll(loadLogs);
    if(tab==='knowledge')poll(loadKnowledge);
    if(tab==='live'){poll(loadBiliConfig);poll(updateLiveStatus2);}
    if(tab==='game'){poll(loadMinecraftConfig);poll(loadPackList);poll(updateMcStatus);poll(updateMcBridgeStatus);}
    if(tab==='chat')document.getElementById('chatInput').focus({preventScroll:true});
    if(tab==='work')poll(refreshWork);
}
function filterConfig(query){
    const value=query.toLocaleLowerCase().trim();let count=0;
    document.querySelectorAll('.config-section').forEach(section=>{
        const visible=!value||section.textContent.toLocaleLowerCase().includes(value);
        section.hidden=!visible;if(visible){count++;if(value)section.open=true;}
    });
    document.getElementById('configEmpty').hidden=count>0;
}
function openModelConfig(){
    switchTab('config');document.getElementById('configSearch').value='';filterConfig('');
    const section=document.getElementById('vrmConfigSection');section.open=true;
    section.scrollIntoView({behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth',block:'start'});
}
function viewerCommand(command,enabled){
    document.getElementById('avatarFrame').contentWindow?.postMessage({type:'mybot-viewer-command',command,enabled},location.origin);
}
function setModelPath(path,force=false){
    path=String(path||'static/vrm/Chocolat.vrm').replace(/\\/g,'/');
    const url=new URL(path,location.origin+'/');
    if(url.origin!==location.origin||!url.pathname.startsWith('/static/')||!url.pathname.toLowerCase().endsWith('.vrm')){
        updateModelState('error','请在人物设置中选择 static 目录内的 .vrm 模型');return;
    }
    if(activeModelPath===url.pathname&&!force)return;
    activeModelPath=url.pathname;
    document.querySelector('[aria-label="独立打开模型展示"]').href='/vrm-viewer?model='+encodeURIComponent(url.pathname);
    document.getElementById('avatarName').textContent=decodeURIComponent(url.pathname.split('/').pop()).replace(/\.vrm$/i,'');
    updateModelState('loading','正在载入 VRM 人物…');
    document.getElementById('avatarFrame').src='/vrm-viewer?embed=1&model='+encodeURIComponent(url.pathname);
    document.getElementById('rotateModel').setAttribute('aria-pressed','false');modelRotating=false;
    clearTimeout(modelTimeout);modelTimeout=setTimeout(()=>updateModelState('error','模型载入超时，请检查路径或重新加载'),45000);
}
function updateModelState(state,message){
    if(state==='vmc')return;
    if(state==='ready'||state==='error')clearTimeout(modelTimeout);
    document.getElementById('heroStage').dataset.modelState=state;
    document.getElementById('modelStatusDot').classList.toggle('ready',state==='ready');
    document.getElementById('modelStatusText').textContent=state==='ready'?'模型就绪 · 可交互预览':message;
    document.getElementById('modelStateText').textContent=state==='ready'?'人物已就绪':state==='error'?'人物未加载':'载入模型中';
    document.getElementById('modelLoadText').textContent=message;
    document.getElementById('modelRetry').hidden=state!=='error';
    if(state==='ready')viewerCommand('pause',currentTab!=='dashboard');
}
function reloadAvatar(){setModelPath(document.getElementById('vrm_model_path').value||activeModelPath,true);}
function toggleModelRotation(){
    if(matchMedia('(prefers-reduced-motion: reduce)').matches){showToast('已根据系统偏好减少动态效果');return;}
    modelRotating=!modelRotating;document.getElementById('rotateModel').setAttribute('aria-pressed',String(modelRotating));viewerCommand('rotate',modelRotating);
}
window.addEventListener('message',event=>{
    const frame=document.getElementById('avatarFrame');
    if(event.origin===location.origin&&event.source===frame.contentWindow&&event.data?.type==='mybot-viewer')updateModelState(event.data.state,event.data.message);
});
async function poll(task){try{await task();}catch(error){if(task===loadStatus)setConnection(false);}}
function setConnection(connected){const el=document.getElementById('connectionStatus');el.className='connection '+(connected?'connected':'disconnected');el.textContent=connected?'终端已连接':'连接中断';}
window.addEventListener('unhandledrejection',event=>{showToast(event.reason?.message||'操作失败，请稍后重试');event.preventDefault();});

// ===== 加载提供商 =====
async function loadProviders(){
    var r=await apiFetch('/api/providers');
    providers=await r.json();
    allModels={};
    for(var k in providers) allModels[k]=providers[k].models||[];
    var opts='<option value="">--</option>';
    for(var k in providers) opts+='<option value="'+k+'">'+providers[k].name+'</option>';
    document.getElementById('mm_provider').innerHTML=opts;
}

function onProviderChange(){
    var prov=document.getElementById('llm_provider').value;
    document.getElementById('customApiBase').style.display=prov==='custom'?'block':'none';
    var models=allModels[prov]||[];
    var d1=document.getElementById('mainModelList'), d2=document.getElementById('subModelList');
    d1.innerHTML=''; d2.innerHTML='';
    models.forEach(function(m){ d1.innerHTML+='<option value="'+m+'">'; d2.innerHTML+='<option value="'+m+'">'; });
}

function toggleTtsProvider(){
    const provider=document.getElementById('tts_provider').value;
    for(const [name,id] of [['qwen','ttsQwenConfig'],['siliconflow','ttsSiliconflowConfig'],['edge','ttsEdgeConfig']])document.getElementById(id).hidden=provider!==name;
}

function toggleCfMode(){
    var m=document.getElementById('cf_mode').value;
    document.getElementById('cfAiConfig').style.display=(m==='ai'||m==='both')?'block':'none';
}

function toggleVmcConfig(){
    document.getElementById('vmcConfigPanel').style.display=document.getElementById('vmc_enabled').checked?'block':'none';
}

function toggleLiveConfig(){
    document.getElementById('liveConfigPanel').style.display=document.getElementById('live_enabled').checked?'block':'none';
}


// ===== 加载状态 =====
function formatUptime(seconds){const hours=Math.floor(seconds/3600),minutes=Math.floor(seconds%3600/60);return hours?hours+'h '+minutes+'m':minutes?minutes+'m '+seconds%60+'s':seconds+'s';}
async function loadStatus(){
    const response=await apiFetch('/api/status'),data=await response.json();
    if(data.error)throw new Error(data.error);
    setConnection(true);
    const system=data.system, adapters=data.adapters||[],plugins=data.plugins||[],stats=data.stats||{};
    const items=[
        [formatUptime(system.uptime_seconds||0),'系统运行时长'],
        [Intl.NumberFormat().format(stats.total_messages||0),'累计消息'],
        [Intl.NumberFormat().format(data.tokens?.total||0),'Token 消耗'],
        [String(plugins.length).padStart(2,'0'),'已加载插件']
    ];
    document.getElementById('statusGrid').innerHTML=items.map(([value,label])=>'<div class="status-item"><div class="value">'+escapeHtml(value)+'</div><div class="label">'+label+'</div></div>').join('');
    function badges(id,list){const parent=document.getElementById(id);parent.replaceChildren();list.forEach(item=>{const badge=document.createElement('span');badge.className='badge';badge.textContent=item.name;parent.append(badge);});if(!list.length)parent.textContent='暂未加载';}
    badges('adapterList',adapters);badges('pluginList',plugins);
    document.getElementById('adapterCount').textContent=adapters.length+' LOADED';
    document.getElementById('pluginCount').textContent=plugins.length+' LOADED';
    document.getElementById('aiStatus').textContent=data.ai?.configured?'AI 模型已配置':'等待配置 AI 模型';
    document.getElementById('aiModel').textContent=data.ai?.model||'前往系统配置填写模型与密钥';
}
async function loadPerformance(){
    const response=await apiFetch('/api/performance'),data=await response.json();
    for(const [key,id] of [['cpu','cpu'],['memory','memory']]){const value=Math.max(0,Math.min(100,Number(data[key])||0));document.getElementById(id+'Value').textContent=value.toFixed(0)+'%';document.getElementById(id+'Bar').style.width=value+'%';}
}

// ===== 统计 =====
async function loadStats(){
    var r=await apiFetch('/api/stats'); var d=await r.json();
    document.getElementById('statsGrid').innerHTML=
        '<div class="status-item"><div class="value">'+d.total_messages+'</div><div class="label">总消息数</div></div>'+
        '<div class="status-item"><div class="value">'+d.tool_calls+'</div><div class="label">工具调用</div></div>'+
        '<div class="status-item"><div class="value">'+Object.keys(d.daily_messages).length+'</div><div class="label">活跃天数</div></div>';
    var days=[]; for(var i=6;i>=0;i--){var dt=new Date();dt.setDate(dt.getDate()-i);var k=dt.toISOString().split('T')[0];days.push({label:k.slice(5),count:d.daily_messages[k]||0});}
    var max=Math.max.apply(null,days.map(function(d){return d.count})); if(max===0) max=1;
    document.getElementById('dailyChart').innerHTML=days.map(function(d){return '<div class="bar" style="height:'+(d.count/max*100)+'%"><div class="val">'+(d.count||'')+'</div><div class="lbl">'+d.label+'</div></div>'}).join('');
}


// ===== 日志 =====
async function loadLogs(){
    const response=await apiFetch('/api/logs'),logs=await response.json(),root=document.getElementById('log');
    const nearBottom=root.scrollHeight-root.scrollTop-root.clientHeight<50;
    root.replaceChildren();
    logs.forEach(log=>{const line=document.createElement('div');line.className='log-line '+(log.role==='user'?'user':'bot');const role=document.createElement('span');role.className='log-role';role.textContent=log.role==='user'?'USER':'MYBOT';line.append(role,document.createTextNode(log.content||''));root.append(line);});
    if(!logs.length)root.textContent='暂无对话日志';if(nearBottom)root.scrollTop=root.scrollHeight;
}
async function clearLogs(){await apiFetch('/api/logs/clear',{method:'POST'});await loadLogs();showToast('日志已清空');}
// ===== 聊天 =====
function appendChat(role,message){
    document.getElementById('chatEmpty')?.remove();
    const line=document.createElement('div');line.className='chat-msg '+role;line.textContent=message;
    const box=document.getElementById('chatBox');box.append(line);box.scrollTop=box.scrollHeight;return line;
}
function usePrompt(message){document.getElementById('chatInput').value=message;sendChat();}
function clearChat(){if(chatBusy){showToast('请等待当前回复完成');return;}document.getElementById('chatBox').replaceChildren();showToast('会话视图已清空，历史记忆未变更');}
async function sendChat(){
    const input=document.getElementById('chatInput'),message=input.value.trim();if(!message||chatBusy)return;
    chatBusy=true;const button=document.getElementById('sendChatButton');button.disabled=true;button.textContent='等待回复';
    appendChat('user',message);input.value='';const pending=appendChat('bot pending','正在等待 AI 回复…');
    const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),35000);
    try{
        const response=await apiFetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message}),signal:controller.signal});
        const data=await response.json();pending.classList.remove('pending');pending.textContent=data.reply||'没有收到回复，请稍后重试';
    }catch(error){pending.classList.remove('pending');pending.textContent=error.name==='AbortError'?'回复超时，请稍后重试':error.message||'连接失败，请稍后重试';}
    finally{clearTimeout(timeout);chatBusy=false;button.disabled=false;button.textContent='发送消息';const box=document.getElementById('chatBox');box.scrollTop=box.scrollHeight;input.focus({preventScroll:true});}
}

// ===== 配置 =====
async function loadAgentConfig(){
    var r=await apiFetch('/api/config'); var d=await r.json();
    document.getElementById('llm_provider').value=d.llm_provider||'deepseek';
    document.getElementById('llm_api_key').value=d.llm_api_key||'';
    document.getElementById('llm_main_model').value=d.llm_main_model||'';
    document.getElementById('llm_sub_model').value=d.llm_sub_model||'';
    document.getElementById('llm_custom_api_base').value=d.llm_custom_api_base||'';
    onProviderChange();
    document.getElementById('main_persona').value=d.main_persona||'';
    document.getElementById('sub_persona').value=d.sub_persona||'';
    var emb=d.embedding||{};
    document.getElementById('emb_api_base').value=emb.api_base||'';
    document.getElementById('emb_api_key').value=emb.api_key||'';
    document.getElementById('emb_model').value=emb.model||'';
    var rerank=d.rerank||{};
    document.getElementById('rerank_api_base').value=rerank.api_base||'';
    document.getElementById('rerank_api_key').value=rerank.api_key||'';
    document.getElementById('rerank_model').value=rerank.model||'';
    document.getElementById('rerank_local_url').value=rerank.local_url||'';
    var behavior=d.behavior||{};
    document.getElementById('proactive').checked=behavior.proactive||false;
    document.getElementById('group_at_only').checked=behavior.group_at_only!==false;
    var mm=d.multimodal||{};
    document.getElementById('multimodal_enabled').checked=mm.enabled||false;
    document.getElementById('mm_provider').value=mm.provider||'';
    document.getElementById('mm_api_key').value=mm.api_key||'';
    document.getElementById('mm_model').value=mm.model||'';
    var tts=d.tts||{};
    document.getElementById('tts_enabled').checked=tts.enabled||false;
    document.getElementById('tts_provider').value=tts.provider||'edge';
    document.getElementById('tts_qwen_api_key').value=tts.qwen_api_key||'';
    document.getElementById('tts_qwen_model').value=tts.qwen_model||'qwen3-tts-flash-realtime';
    document.getElementById('tts_qwen_voice').value=tts.qwen_voice||'Claire';
    document.getElementById('tts_siliconflow_api_key').value=tts.siliconflow_api_key||'';
    document.getElementById('tts_siliconflow_model').value=tts.siliconflow_model||'FunAudioLLM/CosyVoice2-0.5B';
    document.getElementById('tts_siliconflow_voice').value=tts.siliconflow_voice||'FunAudioLLM/CosyVoice2-0.5B:claire';
    document.getElementById('tts_edge_voice').value=tts.edge_voice||'zh-CN-XiaoxiaoNeural';
    document.getElementById('tts_speed').value=tts.speed||1.0;
    toggleTtsProvider();
    var cf=d.content_filter||{};
    document.getElementById('cf_enabled').checked=cf.enabled||false;
    document.getElementById('cf_mode').value=cf.mode||'keyword';
    document.getElementById('cf_block_words').value=(Array.isArray(cf.block_words)?cf.block_words.join(','):String(cf.block_words||''));
    document.getElementById('cf_ai_base').value=cf.ai_provider||'';
    document.getElementById('cf_ai_key').value=cf.ai_api_key||'';
    document.getElementById('cf_ai_model').value=cf.ai_model||'omni-moderation-latest';
    toggleCfMode();
    var stt=d.stt||{};
    document.getElementById('stt_enabled').checked=stt.enabled||false;
    document.getElementById('stt_api_base').value=stt.api_base||'';
    document.getElementById('stt_api_key').value=stt.api_key||'';
    document.getElementById('stt_model').value=stt.model||'whisper-1';
    var l2d=d.live2d||{};
    document.getElementById('live2d_enabled').checked=l2d.enabled||false;
    document.getElementById('live2d_model_name').value=l2d.model_name||'';
    document.getElementById('live2d_model_path').value=l2d.model_path||'';
    document.getElementById('live2d_scale').value=l2d.scale||1.0;
    document.getElementById('live2d_x_offset').value=l2d.x_offset||0;
    document.getElementById('live2d_y_offset').value=l2d.y_offset||0;
    var vrm=d.vrm||{};
    document.getElementById('avatar_enabled').checked=d.avatar?.enabled!==false;
    setModelPath(vrm.model_path);
    document.getElementById('vrm_enabled').checked=vrm.enabled||false;
    document.getElementById('vrm_model_path').value=vrm.model_path||'';
    document.getElementById('vrm_scale').value=vrm.scale||1.0;
    document.getElementById('vrm_x_offset').value=vrm.x_offset||0;
    document.getElementById('vrm_y_offset').value=vrm.y_offset||0;
    var pm=d.plugin_market||{};
    document.getElementById('plugin_market_enabled').checked=pm.enabled||false;
    document.getElementById('plugin_market_url').value=pm.repo_url||'';
    var perm=d.permissions||{};
    document.getElementById('admin_users').value=(perm.admin_users||[]).join(',');
    document.getElementById('blacklist_users').value=(perm.blacklist_users||[]).join(',');
    var adapters=d.adapters||{};
    document.getElementById('onebot_ws_url').value=adapters.onebot_ws_url||'';
    var tg=d.telegram||{};
    document.getElementById('tg_token').value=tg.bot_token||'';
    var liveCfg=d.live||{};
    document.getElementById('live_enabled').checked=liveCfg.enabled||false;
    document.getElementById('live_topic').value=liveCfg.topic||'';
    document.getElementById('sister_name').value=liveCfg.sister_name||'小莓';
    document.getElementById('sister_persona').value=liveCfg.sister_persona||'';
    document.getElementById('danmaku_retention').value=liveCfg.danmaku_retention||5;
    document.getElementById('context_rounds').value=liveCfg.context_rounds||6;
    document.getElementById('reply_max_length').value=liveCfg.reply_max_length||50;
    document.getElementById('live_rtmp_url').value=liveCfg.rtmp_url||'';
    document.getElementById('live_rtmp_key').value=liveCfg.rtmp_key||'';
    document.getElementById('live_ffmpeg_path').value=liveCfg.ffmpeg_path||'ffmpeg';
    var bili=d.bilibili_live||{};
    document.getElementById('bili_admin_users').value=(bili.admin_users||[]).join(',');
    document.getElementById('bili_blacklist_users').value=(bili.blacklist_users||[]).join(',');
    var vmc=d.vmc||{};
    document.getElementById('vmc_enabled').checked=vmc.enabled!==false;
    document.getElementById('vmc_ip').value=vmc.ip||'127.0.0.1';
    document.getElementById('vmc_port').value=vmc.port||39539;
    toggleVmcConfig();
    toggleLiveConfig();
}

async function saveAgentConfig(){
    var data={
        llm_provider:document.getElementById('llm_provider').value,
        llm_api_key:document.getElementById('llm_api_key').value,
        llm_main_model:document.getElementById('llm_main_model').value,
        llm_sub_model:document.getElementById('llm_sub_model').value,
        llm_custom_api_base:document.getElementById('llm_custom_api_base').value,
        main_persona:document.getElementById('main_persona').value,
        sub_persona:document.getElementById('sub_persona').value,
        embedding:{api_base:document.getElementById('emb_api_base').value,api_key:document.getElementById('emb_api_key').value,model:document.getElementById('emb_model').value},
        rerank:{api_base:document.getElementById('rerank_api_base').value,api_key:document.getElementById('rerank_api_key').value,model:document.getElementById('rerank_model').value,local_url:document.getElementById('rerank_local_url').value},
        behavior:{proactive:document.getElementById('proactive').checked,group_at_only:document.getElementById('group_at_only').checked},
        multimodal:{enabled:document.getElementById('multimodal_enabled').checked,provider:document.getElementById('mm_provider').value,api_key:document.getElementById('mm_api_key').value,model:document.getElementById('mm_model').value},
        tts:{enabled:document.getElementById('tts_enabled').checked,provider:document.getElementById('tts_provider').value,
             qwen_api_key:document.getElementById('tts_qwen_api_key').value,qwen_model:document.getElementById('tts_qwen_model').value,qwen_voice:document.getElementById('tts_qwen_voice').value,
             siliconflow_api_key:document.getElementById('tts_siliconflow_api_key').value,siliconflow_model:document.getElementById('tts_siliconflow_model').value,siliconflow_voice:document.getElementById('tts_siliconflow_voice').value,
             edge_voice:document.getElementById('tts_edge_voice').value,
             qwen_speed:parseFloat(document.getElementById('tts_speed').value)||1.0,siliconflow_speed:parseFloat(document.getElementById('tts_speed').value)||1.0,speed:parseFloat(document.getElementById('tts_speed').value)||1.0},
        avatar:{enabled:document.getElementById('avatar_enabled').checked},
        content_filter:{enabled:document.getElementById('cf_enabled').checked,mode:document.getElementById('cf_mode').value,
                       block_words:document.getElementById('cf_block_words').value.split(',').map(function(s){return s.trim()}).filter(Boolean),
                       ai_provider:document.getElementById('cf_ai_base').value,ai_api_key:document.getElementById('cf_ai_key').value,ai_model:document.getElementById('cf_ai_model').value},
        stt:{enabled:document.getElementById('stt_enabled').checked,api_base:document.getElementById('stt_api_base').value,api_key:document.getElementById('stt_api_key').value,model:document.getElementById('stt_model').value},
        live2d:{enabled:document.getElementById('live2d_enabled').checked,model_name:document.getElementById('live2d_model_name').value,model_path:document.getElementById('live2d_model_path').value,scale:parseFloat(document.getElementById('live2d_scale').value)||1.0,x_offset:parseInt(document.getElementById('live2d_x_offset').value)||0,y_offset:parseInt(document.getElementById('live2d_y_offset').value)||0},
        vrm:{enabled:document.getElementById('vrm_enabled').checked,model_path:document.getElementById('vrm_model_path').value,scale:parseFloat(document.getElementById('vrm_scale').value)||1.0,x_offset:parseInt(document.getElementById('vrm_x_offset').value)||0,y_offset:parseInt(document.getElementById('vrm_y_offset').value)||0},
        permissions:{admin_users:document.getElementById('admin_users').value.split(',').map(function(s){return s.trim()}).filter(Boolean),
                     blacklist_users:document.getElementById('blacklist_users').value.split(',').map(function(s){return s.trim()}).filter(Boolean)},
        plugin_market:{enabled:document.getElementById('plugin_market_enabled').checked,repo_url:document.getElementById('plugin_market_url').value},
        adapters:{onebot_ws_url:document.getElementById('onebot_ws_url').value},
        telegram:{enabled:document.getElementById('tg_token').value!=='',bot_token:document.getElementById('tg_token').value},
        live:{enabled:document.getElementById('live_enabled').checked,topic:document.getElementById('live_topic').value,
              sister_name:document.getElementById('sister_name').value,sister_persona:document.getElementById('sister_persona').value,
              danmaku_retention:parseInt(document.getElementById('danmaku_retention').value)||5,context_rounds:parseInt(document.getElementById('context_rounds').value)||6,reply_max_length:parseInt(document.getElementById('reply_max_length').value)||50,
              rtmp_url:document.getElementById('live_rtmp_url').value,rtmp_key:document.getElementById('live_rtmp_key').value,ffmpeg_path:document.getElementById('live_ffmpeg_path').value||'ffmpeg'},
        bilibili_live:{admin_users:document.getElementById('bili_admin_users').value.split(',').map(s=>s.trim()).filter(Boolean),
                       blacklist_users:document.getElementById('bili_blacklist_users').value.split(',').map(s=>s.trim()).filter(Boolean)},
        vmc:{enabled:document.getElementById('vmc_enabled').checked,
             ip:document.getElementById('vmc_ip').value.trim(),
             port:parseInt(document.getElementById('vmc_port').value)||39539}
    };
    await apiFetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    showToast('配置已保存');setModelPath(document.getElementById('vrm_model_path').value);
}

async function reloadConfig(){
    var r=await apiFetch('/api/config/reload',{method:'POST'});
    var d=await r.json();
    showToast(d.status==='ok'?'配置已重载':'重载失败');
}

// ===== 直播 =====
async function startLiveFromPage(){ var topic=document.getElementById('live_topic').value; var withStream=document.getElementById('live_with_stream').checked; var r=await apiFetch('/api/live/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({topic:topic,stream:withStream})}); var d=await r.json(); showToast(d.message||'已开播'); updateLiveStatus2(); }
async function endLiveFromPage(){ var r=await apiFetch('/api/live/stop',{method:'POST'}); var d=await r.json(); showToast(d.message||'已下播'); updateLiveStatus2(); }
async function switchSisFromPage(){ var r=await apiFetch('/api/live/switch_sis',{method:'POST'}); var d=await r.json(); showToast(d.message||'已切换'); updateLiveStatus2(); }
async function switchSisterFromPage(){ var r=await apiFetch('/api/live/switch_sister',{method:'POST'}); var d=await r.json(); showToast(d.message||'已切换'); updateLiveStatus2(); }
async function updateLiveStatus2(){ var r=await apiFetch('/api/live/status'); var d=await r.json();
    document.getElementById('liveStatusText2').textContent=d.status==='offline'?'离线':d.status==='sis'?'妹妹直播中':'姐姐直播中';
    document.getElementById('liveViewers2').textContent=d.viewers; document.getElementById('liveLikes2').textContent=d.likes;
    var history=d.history||[]; var logHtml='';
    history.forEach(function(h){ var role=h.role==='host'?'▣':'▫'; var name=h.name||h.user_name||''; logHtml+='<div style="margin-bottom:4px;">'+role+' <b>'+name+'</b>: '+h.content+'</div>'; });
    document.getElementById('liveDanmakuLog').innerHTML=logHtml||'暂无弹幕';
}
async function saveBiliConfig(){
    var r=await apiFetch('/api/config'); var c=await r.json(); c.bilibili_live=c.bilibili_live||{};
    c.bilibili_live.room_id=document.getElementById('bili_room_id').value;
    c.bilibili_live.cookie=document.getElementById('bili_cookie').value;
    c.bilibili_live.uid=document.getElementById('bili_uid').value;
    c.bilibili_live.admin_users=document.getElementById('bili_admin_users_live').value.split(',').map(s=>s.trim()).filter(Boolean);
    c.bilibili_live.blacklist_users=document.getElementById('bili_blacklist_users_live').value.split(',').map(s=>s.trim()).filter(Boolean);
    await apiFetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(c)});
    showToast('B站配置已保存，请重启框架使直播适配器生效');
}
async function loadBiliConfig(){
    var r=await apiFetch('/api/config'); var d=await r.json(); var b=d.bilibili_live||{};
    document.getElementById('bili_room_id').value=b.room_id||'';
    document.getElementById('bili_cookie').value=b.cookie||'';
    document.getElementById('bili_uid').value=b.uid||'';
    document.getElementById('bili_admin_users_live').value=(b.admin_users||[]).join(',');
    document.getElementById('bili_blacklist_users_live').value=(b.blacklist_users||[]).join(',');
}
async function saveLiveStreamConfig(){
    var r=await apiFetch('/api/config'); var c=await r.json(); c.live=c.live||{};
    c.live.rtmp_url=document.getElementById('live_rtmp_url').value;
    c.live.rtmp_key=document.getElementById('live_rtmp_key').value;
    c.live.ffmpeg_path=document.getElementById('live_ffmpeg_path').value||'ffmpeg';
    await apiFetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(c)});
    showToast('推流配置已保存');
}

// ===== 插件 =====
async function loadPluginCards(){
    var r=await apiFetch('/api/plugins'); var plugins=await r.json(); var html='';
    plugins.forEach(function(p){
        html+='<div class="plugin-card"><details><summary>'+p.name+' '+(p.has_event_handler?'▣':'▣')+' '+(p.has_schedule?'○':'')+'</summary><div style="margin-top:12px;">'+renderConfigForm(p)+'</div></details></div>';
    });
    document.getElementById('pluginCards').innerHTML=html||'<p>暂无插件</p>';
}
function renderConfigForm(plugin){
    if(!plugin.config_schema) return '<p>此插件无配置项</p>';
    var form='', schema=plugin.config_schema, config=plugin.config||{};
    for(var key in schema.properties||{}){
        var prop=schema.properties[key], label=prop.title||key, value=config[key]!==undefined?config[key]:(prop.default||'');
        if(prop.type==='boolean') form+='<label><input type="checkbox" id="cfg_'+plugin.name+'_'+key+'" '+(value?'checked':'')+'> '+label+'</label>';
        else form+='<label>'+label+'</label><input id="cfg_'+plugin.name+'_'+key+'" value="'+value+'">';
    }
    form+='<button class="btn sm" onclick="savePluginConfig(\''+plugin.name+'\')">保存</button>';
    return form;
}
async function savePluginConfig(name){
    var r=await apiFetch('/api/plugins/'+name+'/config'); var d=await r.json();
    var schema=d.schema, config={};
    for(var key in schema.properties){ var el=document.getElementById('cfg_'+name+'_'+key); config[key]=el.type==='checkbox'?el.checked:el.value; }
    await apiFetch('/api/plugins/'+name+'/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(config)});
    showToast('配置已保存');
}
async function uploadPlugin(){
    var file=document.getElementById('pluginZip').files[0]; if(!file){ showToast('请选择 ZIP 文件'); return; }
    var fd=new FormData(); fd.append('file',file);
    var resp=await apiFetch('/api/plugins/upload',{method:'POST',body:fd}); var result=await resp.json();
    var msg=document.getElementById('uploadMsg');
    if(resp.ok){ msg.innerHTML='<span style="color:var(--green)">已安装</span>'; document.getElementById('pluginZip').value=''; loadPluginCards(); }
    else msg.innerHTML='<span style="color:var(--red)">'+result.error+'</span>';
}
async function createPlugin(){
    var name=document.getElementById('newPluginName').value.trim(); if(!name){ showToast('请输入插件名'); return; }
    var r=await apiFetch('/api/plugins/scaffold',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,description:''})});
    var d=await r.json(); showToast(d.status==='ok'?'插件 '+name+'.py 已创建':d.error); loadPluginCards();
}

// ===== 知识库 =====
async function loadKnowledge(){
    var r=await apiFetch('/api/knowledge'); var docs=await r.json(); var html='';
    docs.forEach(function(d){
        html+='<div class="plugin-card"><details><summary>│ '+d.title+' <span style="font-size:0.7rem;color:var(--text2)">'+(d.tags||[]).map(function(t){return '#'+t}).join(' ')+'</span></summary><p style="margin-top:8px;white-space:pre-wrap;">'+d.content+'</p><button class="btn sm ghost" onclick="deleteKnowledge(\''+d.file+'\')" style="margin-top:8px;">× 删除</button></details></div>';
    });
    document.getElementById('knowledgeList').innerHTML=html||'<p>暂无知识</p>';
}
async function addKnowledge(){
    var title=document.getElementById('kbTitle').value.trim(), content=document.getElementById('kbContent').value.trim(), tags=document.getElementById('kbTags').value.trim();
    if(!title||!content){ showToast('标题和内容不能为空'); return; }
    var r=await apiFetch('/api/knowledge',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:title,content:content,tags:tags})}); var d=await r.json();
    if(d.status==='ok'){ showToast('添加成功'); document.getElementById('kbTitle').value=''; document.getElementById('kbContent').value=''; document.getElementById('kbTags').value=''; loadKnowledge(); }
    else showToast(d.error);
}
async function deleteKnowledge(fname){ if(!confirm('确定删除？'))return; await apiFetch('/api/knowledge/'+fname,{method:'DELETE'}); loadKnowledge(); }

// ===== VMC 测试 =====
async function testVmcConnection(){
    var ip=document.getElementById('vmc_ip').value.trim();
    var port=parseInt(document.getElementById('vmc_port').value)||39539;
    var resultEl=document.getElementById('vmc_test_result');
    resultEl.textContent='│ 测试中...'; resultEl.style.color='var(--text2)';
    try{
        var resp=await apiFetch('/api/vmc/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ip:ip,port:port})});
        var data=await resp.json();
        if(data.success){ resultEl.textContent='● 连接成功！'; resultEl.style.color='var(--green)'; }
        else { resultEl.textContent='× '+data.message; resultEl.style.color='var(--red)'; }
    }catch(e){ resultEl.textContent='× 测试失败: '+e.message; resultEl.style.color='var(--red)'; }
}

// ===== Minecraft 游戏 =====
async function loadMinecraftConfig(){
    var r=await apiFetch('/api/minecraft/config'); var d=await r.json();
    document.getElementById('mc_enabled').checked=d.enabled;
    document.getElementById('mc_host').value=d.host;
    document.getElementById('mc_port').value=d.port;
    document.getElementById('mc_username').value=d.username;
    document.getElementById('mc_auth').value=d.auth;
    toggleMcConfig();
}
function toggleMcConfig(){
    var p=document.getElementById('mcConfigPanel');
    p.style.display=document.getElementById('mc_enabled').checked?'block':'none';
}
async function saveMinecraftConfig(){
    var data={
        enabled:document.getElementById('mc_enabled').checked,
        host:document.getElementById('mc_host').value.trim(),
        port:parseInt(document.getElementById('mc_port').value)||25565,
        username:document.getElementById('mc_username').value.trim()||'MyBot_AI',
        auth:document.getElementById('mc_auth').value
    };
    var r=await apiFetch('/api/minecraft/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    var result=await r.json();
    document.getElementById('mcConfigStatus').textContent=result.status==='ok'?'● 已保存':'× 失败';
}
async function loadPackList(){
    var r=await apiFetch('/api/minecraft/packs'); var packs=await r.json(); var html='';
    if(packs.length===0) html='<p>暂无整合包</p>';
    else{
        packs.forEach(function(p){
            html+='<div class="game-pack-item"><span>'+p.name+' ('+(p.size/1024/1024).toFixed(1)+' MB)</span><button class="btn sm ghost" onclick="deletePack(\''+p.name+'\')">× 删除</button></div>';
        });
    }
    document.getElementById('packList').innerHTML=html;
}
async function uploadPack(){
    var fileInput=document.getElementById('packUpload');
    if(!fileInput.files.length){ showToast('请选择 ZIP 文件'); return; }
    var fd=new FormData(); fd.append('file',fileInput.files[0]);
    var r=await apiFetch('/api/minecraft/packs',{method:'POST',body:fd});
    var result=await r.json();
    if(r.ok){ showToast('上传成功'); loadPackList(); } else { showToast('失败：'+result.error); }
}
async function deletePack(name){
    if(!confirm('确定删除 '+name+' ？')) return;
    var r=await apiFetch('/api/minecraft/packs/'+name,{method:'DELETE'});
    if(r.ok){ loadPackList(); } else { showToast('删除失败'); }
}
async function updateMcBridgeStatus(){
    const response=await apiFetch('/api/minecraft/status'),data=await response.json();
    document.getElementById('mcBridgeCount').textContent=data.connected?'已连接':'未连接';
}
function refreshMcBridgeStatus(){ updateMcBridgeStatus(); }

// ===== 新增：Minecraft 实时状态更新 =====
async function updateMcStatus(){
    try {
        var r = await apiFetch('/api/minecraft/status');
        var data = await r.json();
        if (data.error) {
            document.getElementById('mc_coord').textContent = '未连接';
            document.getElementById('mc_health').textContent = '-';
            document.getElementById('mc_food').textContent = '-';
            document.getElementById('mc_gamemode').textContent = '-';
            document.getElementById('mc_players').textContent = '-';
            document.getElementById('mc_connected').textContent = '×';
            return;
        }
        var pos = data.position || [0,0,0];
        document.getElementById('mc_coord').textContent = `${pos[0].toFixed(1)}, ${pos[1].toFixed(1)}, ${pos[2].toFixed(1)}`;
        document.getElementById('mc_health').textContent = data.health ?? '-';
        document.getElementById('mc_food').textContent = data.food ?? '-';
        document.getElementById('mc_gamemode').textContent = data.game_mode || '-';
        var players = (data.nearby_players || []).map(p => p.name).join(', ') || '无';
        document.getElementById('mc_players').textContent = players;
        document.getElementById('mc_connected').textContent = data.connected ? '●' : '×';
    } catch(e) {
        console.warn('获取 Minecraft 状态失败', e);
    }
}


// ===== 初始化与按需刷新 =====
function updateClock(){
    const now=new Date();
    document.getElementById('clockTime').textContent=now.toLocaleTimeString('zh-CN',{hour12:false});
    document.getElementById('clockDate').textContent=now.toLocaleDateString('zh-CN',{month:'2-digit',day:'2-digit'});
}
async function initializeDashboard(){
    try{if(localStorage.getItem('mybot_hud_soft')==='true')toggleTheme();}catch{}
    updateClock();
    await loadProviders();await loadAgentConfig();
    await Promise.all([loadStatus(),loadPerformance()]);
    const initial=location.hash.slice(1);if(pages[initial])switchTab(initial);
}
initializeDashboard().catch(error=>{setConnection(false);showToast(error.message||'初始化失败，请刷新页面');});
setInterval(updateClock,1000);
setInterval(()=>{if(!document.hidden){poll(loadStatus);if(currentTab==='dashboard')poll(loadPerformance);}},5000);
setInterval(()=>{
    if(document.hidden)return;
    if(currentTab==='logs')poll(loadLogs);
    if(currentTab==='stats')poll(loadStats);
    if(currentTab==='live')poll(updateLiveStatus2);
    if(currentTab==='game'){poll(updateMcStatus);poll(updateMcBridgeStatus);}
},4000);
document.addEventListener('visibilitychange',()=>viewerCommand('pause',document.hidden||currentTab!=='dashboard'));
