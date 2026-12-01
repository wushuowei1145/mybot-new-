/* MyBot Console — 页面逻辑（无构建步骤，原生 JS） */
(function () {
  'use strict';
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const MASK = '********';

  // ---------------- 通用请求 ----------------
  async function api(path, opt = {}) {
    const init = Object.assign({ headers: {} }, opt);
    if (opt.json !== undefined) {
      init.method = init.method || 'POST';
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opt.json);
    }
    const r = await fetch(path, init);
    if (r.status === 401) { location.href = '/login'; throw new Error('未登录'); }
    let data = null;
    try { data = await r.json(); } catch (_) { /* 非 JSON */ }
    if (!r.ok) throw new Error((data && (data.error || data.detail)) || ('HTTP ' + r.status));
    return data;
  }
  let toastTimer;
  function toast(msg, bad) {
    const t = $('#toast');
    t.textContent = msg; t.classList.toggle('bad', !!bad); t.classList.add('show');
    clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove('show'), 2400);
  }
  const fail = (e) => toast(e.message || String(e), true);

  // ---------------- 时钟 / 心跳 ----------------
  setInterval(() => { $('#clock').textContent = new Date().toTimeString().slice(0, 8); }, 1000);

  // ---------------- 模式切换 ----------------
  const MODE_KEY = 'mybot_console_mode';
  function applyMode(m, animate) {
    if (m !== 'work') m = 'companion';
    const go = () => {
      document.body.dataset.mode = m;
      const stage = $('#avatarStage');
      (m === 'work' ? $('#dockWork') : $('#dockMain')).appendChild(stage);
      window.Avatar && Avatar.setMode(m);
      localStorage.setItem(MODE_KEY, m);
      if (m === 'work') { showPanel(currentPanel); } else { stopPanelTimer(); }
    };
    if (!animate) return go();
    const w = $('#modeWipe');
    $('#wipeSub').textContent = m === 'work' ? 'OPERATIONS / 02' : 'COMPANION / 01';
    w.classList.remove('run'); void w.offsetWidth; w.classList.add('run');
    setTimeout(go, 200);
  }
  $$('.mode-btn').forEach((b) => b.addEventListener('click', () => {
    if (document.body.dataset.mode !== b.dataset.to) applyMode(b.dataset.to, true);
  }));
  document.addEventListener('keydown', (e) => {   // Alt+1 / Alt+2 切换
    if (e.altKey && (e.key === '1' || e.key === '2')) { e.preventDefault(); applyMode(e.key === '2' ? 'work' : 'companion', true); }
  });

  // ---------------- 聊天 ----------------
  const messages = [];
  let busy = false;
  function nowStr() { return new Date().toTimeString().slice(0, 5); }
  function renderChat() {
    const log = $('#chatLog');
    if (!messages.length) {
      log.innerHTML = '<div class="chat-empty"><b>HELLO</b>在下方输入，开始对话</div>';
    } else {
      log.innerHTML = messages.map((m, i) =>
        `<div class="msg ${m.role}${m.pending ? ' pending' : ''}${m.err ? ' err' : ''}">
           <div class="msg-meta"><span>${m.role === 'user' ? 'YOU' : 'MYBOT'}</span><span>${String(i + 1).padStart(3, '0')}</span><span>${m.time}</span></div>
           <div class="msg-body">${esc(m.text)}</div></div>`).join('');
      log.scrollTop = log.scrollHeight;
    }
    const mini = $('#miniLog');
    mini.innerHTML = messages.slice(-8).map((m) =>
      `<div class="m ${m.role}"><b>${m.role === 'user' ? 'YOU' : 'BOT'}</b>${esc(m.pending ? '…' : m.text)}</div>`).join('');
    mini.scrollTop = mini.scrollHeight;
  }
  function setBusy(b) {
    busy = b; document.body.classList.toggle('is-busy', b);
    $('#sendBtn').disabled = b;
    $('#chatStateText').textContent = b ? '思考中' : '在线 · 待命';
  }
  async function send(text) {
    text = (text || '').trim();
    if (!text || busy) return;
    messages.push({ role: 'user', text, time: nowStr() });
    const pending = { role: 'bot', text: '', time: nowStr(), pending: true };
    messages.push(pending);
    renderChat(); setBusy(true);
    Avatar.setState('thinking');
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 40000);
      const d = await api('/api/chat', { json: { message: text }, signal: ctrl.signal });
      clearTimeout(timer);
      pending.text = (d && d.reply) || '（空回复）';
      pending.pending = false;
      if (/^出错了|思考太久/.test(pending.text)) pending.err = true;
      Avatar.speak(pending.text);
    } catch (e) {
      pending.pending = false; pending.err = true;
      pending.text = e.name === 'AbortError' ? '请求超时，请重试' : ('请求失败：' + e.message);
      Avatar.setState('idle'); Avatar.react('surprise');
    }
    setBusy(false); renderChat();
  }
  const input = $('#chatInput');
  input.addEventListener('input', () => {
    input.style.height = 'auto'; input.style.height = Math.min(140, input.scrollHeight) + 'px';
    if (!busy) Avatar.setState(input.value.trim() ? 'listening' : 'idle');
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('#chatForm').requestSubmit(); }
  });
  input.addEventListener('blur', () => { if (!busy && !input.value.trim()) Avatar.setState('idle'); });
  $('#chatForm').addEventListener('submit', (e) => { e.preventDefault(); const v = input.value; input.value = ''; input.style.height = 'auto'; send(v); });
  $('#miniForm').addEventListener('submit', (e) => { e.preventDefault(); const i = $('#miniInput'); const v = i.value; i.value = ''; send(v); });
  $('#btnClearChat').addEventListener('click', () => { messages.length = 0; renderChat(); });

  // ---------------- 工作模式面板 ----------------
  const PANELS = { overview: '总览', stats: '统计', config: '配置', plugins: '插件', knowledge: '知识库', live: '直播', game: '游戏', logs: '日志' };
  let currentPanel = 'overview', panelTimer = null;
  function stopPanelTimer() { clearInterval(panelTimer); panelTimer = null; }
  function showPanel(name) {
    currentPanel = name;
    $$('#workNav button').forEach((b) => b.classList.toggle('active', b.dataset.panel === name));
    $$('.panel').forEach((p) => p.classList.toggle('active', p.dataset.panel === name));
    const idx = Object.keys(PANELS).indexOf(name) + 1;
    $('#wtCode').textContent = String(idx).padStart(2, '0');
    $('#wtName').textContent = PANELS[name];
    stopPanelTimer();
    const load = loaders[name];
    if (load) {
      load().catch(fail);
      const every = { overview: 5000, live: 5000, game: 3000, logs: 3000 }[name];
      if (every) panelTimer = setInterval(() => {
        if (name === 'logs' && !$('#lgAuto').checked) return;
        load().catch(() => {});
      }, every);
    }
  }
  $$('#workNav button').forEach((b) => b.addEventListener('click', () => showPanel(b.dataset.panel)));

  const tile = (k, v, hot) => `<div class="tile${hot ? ' hot' : ''}"><div class="k">${esc(k)}</div><div class="v">${v}</div></div>`;
  const fmtUptime = (s) => { s = s | 0; const h = (s / 3600) | 0, m = ((s % 3600) / 60) | 0; return h ? `${h}<small>h</small>${m}<small>m</small>` : `${m}<small>m</small>${s % 60}<small>s</small>`; };
  const fmtSize = (n) => n > 1048576 ? (n / 1048576).toFixed(1) + ' MB' : (n / 1024).toFixed(0) + ' KB';

  const loaders = {
    async overview() {
      const [d, p] = await Promise.all([api('/api/status'), api('/api/performance').catch(() => null)]);
      if (d.error) { $('#ovTiles').innerHTML = tile('状态', esc(d.error)); return; }
      const s = d.system || {}, t = d.tokens || {};
      $('#ovTiles').innerHTML =
        tile('运行', s.running ? 'ONLINE' : 'OFFLINE', true) + tile('运行时长', fmtUptime(s.uptime_seconds)) +
        tile('TOKEN', (t.total || 0).toLocaleString()) + tile('消息', ((d.stats || {}).total_messages || 0).toLocaleString()) +
        tile('PYTHON', esc(s.python_version || '-'));
      $('#ovAdapters').innerHTML = (d.adapters || []).map((a) => `<span class="chip${a.running ? ' on' : ''}"><i></i>${esc(a.name)}</span>`).join('') || '<span class="note">无</span>';
      $('#ovPlugins').innerHTML = (d.plugins || []).map((x) => `<span class="chip on"><i></i>${esc(x.name)}</span>`).join('') || '<span class="note">无</span>';
      if (p) {
        const m = (k, v, unit = '%', max = 100) => `<div class="meter${v / max > .85 ? ' high' : ''}"><span>${k}</span><div class="bar"><i style="width:${Math.min(100, v / max * 100)}%"></i></div><span class="num">${v}${unit}</span></div>`;
        $('#ovPerf').innerHTML = m('CPU', p.cpu) + m('内存', p.memory) + m('磁盘', p.disk) + m('进程', p.process_memory, 'MB', 2048);
      }
    },
    async stats() {
      const d = await api('/api/stats');
      const daily = d.daily_messages || {};
      $('#stTiles').innerHTML = tile('总消息', d.total_messages || 0, true) + tile('工具调用', d.tool_calls || 0) +
        tile('活跃天数', Object.keys(daily).length) + tile('启动于', esc((d.start_time || '').replace('T', ' ').slice(5, 16)));
      const days = [];
      for (let i = 6; i >= 0; i--) {
        const dt = new Date(); dt.setDate(dt.getDate() - i);
        const k = `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')}`;
        days.push({ k, n: daily[k] || 0, today: i === 0 });
      }
      const max = Math.max(1, ...days.map((x) => x.n));
      $('#stBars').innerHTML = days.map((x) => `<div class="col${x.today ? ' today' : ''}"><b>${x.n || ''}</b><i style="height:${x.n / max * 85}%"></i><span>${x.k.slice(5)}</span></div>`).join('');
    },
    config: loadConfig,
    async plugins() {
      const list = await api('/api/plugins');
      $('#plList').innerHTML = list.map((p) => {
        const props = (p.config_schema && p.config_schema.properties) || {};
        const cfg = p.config || {};
        const fields = Object.keys(props).map((k) => {
          const pr = props[k], v = cfg[k] !== undefined ? cfg[k] : (pr.default !== undefined ? pr.default : '');
          const id = `pl_${p.name}_${k}`;
          if (pr.type === 'boolean') return `<label class="check"><input type="checkbox" data-k="${esc(k)}" data-t="boolean" ${v ? 'checked' : ''}> ${esc(pr.title || k)}</label>`;
          return `<label>${esc(pr.title || k)}<input type="${pr.type === 'number' || pr.type === 'integer' ? 'number' : 'text'}" data-k="${esc(k)}" data-t="${esc(pr.type || 'string')}" value="${esc(v)}" id="${esc(id)}"></label>`;
        }).join('');
        return `<details class="item" data-name="${esc(p.name)}"><summary><span>${esc(p.name)}</span><span class="sp"></span>
          <em>${p.has_event_handler ? 'EVENT' : ''} ${p.has_commands ? 'CMD' : ''} ${p.has_schedule ? 'SCHED' : ''}</em></summary>
          <div class="item-body">${fields ? `<div class="form-grid">${fields}</div><button class="btn primary" data-act="save-plugin">保存</button>` : '<span class="note">此插件没有配置项</span>'}</div></details>`;
      }).join('') || '<p class="note">暂无插件</p>';
    },
    async knowledge() {
      const docs = await api('/api/knowledge');
      $('#kbList').innerHTML = docs.map((d) => `<details class="item"><summary><span>${esc(d.title)}</span><span class="sp"></span><em>${(d.tags || []).map((t) => '#' + esc(t)).join(' ')}</em></summary>
        <div class="item-body"><pre>${esc(d.content)}</pre><button class="btn danger" data-act="del-kb" data-f="${esc(d.file)}">删除</button></div></details>`).join('') || '<p class="note">暂无条目</p>';
    },
    async live() {
      const d = await api('/api/live/status');
      const st = { offline: '离线', sis: '妹妹直播中', sister: '姐姐直播中' }[d.status] || esc(d.status);
      $('#lvTiles').innerHTML = tile('状态', st, d.status !== 'offline') + tile('观众', d.viewers || 0) + tile('点赞', d.likes || 0);
      const h = d.history || [];
      $('#lvHistory').innerHTML = h.length ? h.slice(-80).map((x) => {
        if (typeof x === 'string') return `<div class="ln">${esc(x)}</div>`;
        const who = x.user || x.uname || x.name || x.role || '';
        const txt = x.msg || x.message || x.content || x.text || JSON.stringify(x);
        return `<div class="ln"><b>${esc(who)}</b>${esc(txt)}</div>`;
      }).join('') : '<div class="empty">暂无记录</div>';
    },
    async game() {
      const [s, c, packs] = await Promise.all([
        api('/api/minecraft/status').catch((e) => ({ error: e.message })),
        gameLoaded ? null : api('/api/minecraft/config'),
        api('/api/minecraft/packs').catch(() => []),
      ]);
      if (s.error) {
        $('#mcTiles').innerHTML = tile('连接', 'OFFLINE') + tile('坐标', '-') + tile('血量', '-') + tile('饥饿', '-');
      } else {
        const pos = s.position || [0, 0, 0];
        $('#mcTiles').innerHTML = tile('连接', s.connected ? 'ONLINE' : 'OFFLINE', s.connected) +
          tile('坐标', pos.map((v) => Number(v).toFixed(0)).join(' / ')) + tile('血量', `${s.health ?? '-'}<small>/20</small>`) +
          tile('饥饿', `${s.food ?? '-'}<small>/20</small>`) + tile('模式', esc(s.game_mode || '-')) +
          tile('周围玩家', esc((s.nearby_players || []).map((p) => p.name).join(', ') || '无'));
      }
      if (c) {
        gameLoaded = true;
        $('#mcEnabled').checked = !!c.enabled; $('#mcHost').value = c.host || ''; $('#mcPort').value = c.port || 25565;
        $('#mcUser').value = c.username || ''; $('#mcAuth').value = c.auth || 'offline';
      }
      $('#mcPacks').innerHTML = packs.map((p) => `<div class="flat-item"><span>${esc(p.name)}</span><em>${fmtSize(p.size)}</em><button class="btn danger" data-act="del-pack" data-f="${esc(p.name)}">删除</button></div>`).join('');
    },
    async logs() {
      const logs = await api('/api/logs');
      const el = $('#lgList'); const atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 20;
      el.innerHTML = logs.length ? logs.map((l) => `<div class="ln"><b>[${esc(l.role)}]</b>${esc(l.content)}</div>`).join('') : '<div class="empty">暂无日志</div>';
      if (atBottom) el.scrollTop = el.scrollHeight;
    },
  };
  let gameLoaded = false;

  // ---------------- 配置树（按 agents.yaml 结构自动生成） ----------------
  let cfgData = null;
  async function loadConfig() {
    cfgData = await api('/api/config');
    const tree = $('#cfgTree'); tree.innerHTML = '';
    tree.appendChild(buildNode(cfgData, [], true));
  }
  function isSecret(k) { return /key|cookie|token|secret|password|sessdata/i.test(k); }
  function buildNode(obj, path, root) {
    const frag = document.createDocumentFragment();
    Object.keys(obj || {}).forEach((k) => {
      const v = obj[k], p = path.concat(k);
      if (v && typeof v === 'object' && !Array.isArray(v)) {
        const g = document.createElement('div'); g.className = 'cfg-group';
        g.innerHTML = `<div class="cfg-gtitle">${esc(k)}<span class="note" style="margin:0">${Object.keys(v).length}</span></div><div class="cfg-gbody"></div>`;
        g.firstChild.addEventListener('click', () => g.classList.toggle('open'));
        g.lastChild.appendChild(buildNode(v, p, false));
        frag.appendChild(g);
        return;
      }
      const f = document.createElement('div'); f.className = 'cfg-field';
      const id = 'cfg_' + p.join('__');
      let ctl;
      if (typeof v === 'boolean') ctl = `<label class="check"><input type="checkbox" id="${esc(id)}" ${v ? 'checked' : ''}> 启用</label>`;
      else if (typeof v === 'number') ctl = `<input type="number" step="any" id="${esc(id)}" value="${esc(v)}">`;
      else if (Array.isArray(v) && v.every((x) => x == null || typeof x !== 'object')) ctl = `<input type="text" id="${esc(id)}" value="${esc(v.join(', '))}" placeholder="逗号分隔">`;
      else if (Array.isArray(v) || (v && typeof v === 'object')) ctl = `<textarea rows="4" id="${esc(id)}">${esc(JSON.stringify(v, null, 2))}</textarea>`;
      else if (typeof v === 'string' && (v.length > 80 || v.indexOf('\n') >= 0)) ctl = `<textarea rows="4" id="${esc(id)}">${esc(v)}</textarea>`;
      else ctl = `<input type="${isSecret(k) ? 'password' : 'text'}" id="${esc(id)}" value="${esc(v == null ? '' : v)}"${v == null ? ' placeholder="(空)"' : ''}>`;
      f.innerHTML = `<label for="${esc(id)}">${esc(k)}</label>${ctl}`;
      f.addEventListener('input', () => f.classList.add('changed'));
      f.addEventListener('change', () => f.classList.add('changed'));
      frag.appendChild(f);
    });
    return frag;
  }
  function collect(obj, path) {
    const out = Array.isArray(obj) ? [] : {};
    Object.keys(obj || {}).forEach((k) => {
      const v = obj[k], p = path.concat(k);
      if (v && typeof v === 'object' && !Array.isArray(v)) { out[k] = collect(v, p); return; }
      const el = document.getElementById('cfg_' + p.join('__'));
      if (!el) { out[k] = v; return; }
      if (typeof v === 'boolean') out[k] = el.checked;
      else if (typeof v === 'number') out[k] = el.value === '' ? v : Number(el.value);
      else if (Array.isArray(v) && el.tagName === 'INPUT') {
        const parts = el.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
        const numeric = v.length && v.every((x) => typeof x === 'number');
        out[k] = numeric ? parts.map(Number) : parts;
      } else if (Array.isArray(v) || (v && typeof v === 'object')) {
        try { out[k] = JSON.parse(el.value); } catch (_) { throw new Error(`“${p.join('.')}” 不是合法的 JSON`); }
      } else if (v == null) out[k] = el.value === '' ? v : el.value;
      else out[k] = el.value;
    });
    return out;
  }
  $('#cfgReload').addEventListener('click', () => loadConfig().then(() => toast('已重新读取')).catch(fail));
  $('#cfgSave').addEventListener('click', async () => {
    try {
      if (!cfgData) return;
      const data = collect(cfgData, []);
      await api('/api/config', { json: data });
      toast('配置已保存'); await loadConfig();
    } catch (e) { fail(e); }
  });
  $('#cfgApply').addEventListener('click', () => api('/api/config/reload', { method: 'POST' })
    .then((d) => d && d.error ? toast(d.error, true) : toast('AI 已按新配置重载')).catch(fail));

  // ---------------- 各面板按钮 ----------------
  document.addEventListener('click', async (e) => {
    const b = e.target.closest('[data-act]'); if (!b) return;
    try {
      if (b.dataset.act === 'save-plugin') {
        const box = b.closest('.item'), name = box.dataset.name, cfg = {};
        $$('[data-k]', box).forEach((i) => {
          const t = i.dataset.t;
          cfg[i.dataset.k] = t === 'boolean' ? i.checked : (t === 'number' || t === 'integer') ? Number(i.value) : i.value;
        });
        await api('/api/plugins/' + encodeURIComponent(name) + '/config', { json: cfg });
        toast('插件配置已保存');
      } else if (b.dataset.act === 'del-kb') {
        if (!confirm('确定删除这条知识？')) return;
        await api('/api/knowledge/' + encodeURIComponent(b.dataset.f), { method: 'DELETE' });
        loaders.knowledge();
      } else if (b.dataset.act === 'del-pack') {
        if (!confirm('确定删除整合包 ' + b.dataset.f + '？')) return;
        await api('/api/minecraft/packs/' + encodeURIComponent(b.dataset.f), { method: 'DELETE' });
        loaders.game();
      }
    } catch (err) { fail(err); }
  });
  async function upload(path, fileInput) {
    const f = fileInput.files[0]; if (!f) throw new Error('请先选择 ZIP 文件');
    const fd = new FormData(); fd.append('file', f);
    const d = await api(path, { method: 'POST', body: fd });
    fileInput.value = ''; return d;
  }
  $('#plUpload').addEventListener('click', () => upload('/api/plugins/upload', $('#plZip')).then(() => { toast('插件已安装'); loaders.plugins(); }).catch(fail));
  $('#plCreate').addEventListener('click', async () => {
    const name = $('#plNew').value.trim(); if (!name) return toast('请输入插件名', true);
    try { const d = await api('/api/plugins/scaffold', { json: { name, description: '' } });
      if (d.error) throw new Error(d.error); toast('已创建 ' + name + '.py'); $('#plNew').value = ''; loaders.plugins(); } catch (e) { fail(e); }
  });
  $('#kbAdd').addEventListener('click', async () => {
    const title = $('#kbTitle').value.trim(), content = $('#kbContent').value.trim(), tags = $('#kbTags').value.trim();
    if (!title || !content) return toast('标题和内容不能为空', true);
    try { const d = await api('/api/knowledge', { json: { title, content, tags } });
      if (d.error) throw new Error(d.error);
      $('#kbTitle').value = $('#kbContent').value = $('#kbTags').value = ''; toast('已添加'); loaders.knowledge(); } catch (e) { fail(e); }
  });
  const liveAct = (path, body) => api(path, { json: body || {} }).then((d) => { toast((d && (d.message || d.error)) || '完成', d && d.error); loaders.live(); }).catch(fail);
  $('#lvStart').addEventListener('click', () => liveAct('/api/live/start', { topic: $('#lvTopic').value, stream: $('#lvStream').checked }));
  $('#lvStop').addEventListener('click', () => { if (confirm('确定下播？')) liveAct('/api/live/stop'); });
  $('#lvSis').addEventListener('click', () => liveAct('/api/live/switch_sis'));
  $('#lvSister').addEventListener('click', () => liveAct('/api/live/switch_sister'));
  $('#mcSave').addEventListener('click', () => api('/api/minecraft/config', { json: {
    enabled: $('#mcEnabled').checked, host: $('#mcHost').value.trim(), port: Number($('#mcPort').value) || 25565,
    username: $('#mcUser').value.trim(), auth: $('#mcAuth').value } }).then(() => toast('已保存，重启后生效')).catch(fail));
  $('#mcSend').addEventListener('click', () => {
    const c = $('#mcCmd').value.trim(); if (!c) return;
    api('/api/minecraft/command', { json: { command: c } }).then((d) => { toast(d.error || '已发送', !!d.error); if (!d.error) $('#mcCmd').value = ''; }).catch(fail);
  });
  $('#mcPackUp').addEventListener('click', () => upload('/api/minecraft/packs', $('#mcPack')).then(() => { toast('已上传'); loaders.game(); }).catch(fail));
  $('#lgClear').addEventListener('click', () => { if (confirm('清空对话日志？')) api('/api/logs/clear', { method: 'POST' }).then(() => loaders.logs()).catch(fail); });

  // ---------------- 后端心跳 ----------------
  async function heartbeat() {
    const dot = $('#sysDot');
    try { const d = await api('/api/status'); dot.className = 'sys-dot ' + (d && !d.error ? 'ok' : 'bad'); }
    catch (_) { dot.className = 'sys-dot bad'; }
  }
  heartbeat(); setInterval(heartbeat, 10000);

  // ---------------- 启动 ----------------
  (async function boot() {
    renderChat();
    let server = null;
    try { const c = await api('/api/config'); server = c && c.live2d; } catch (_) { /* 未登录会跳转；其它错误按本地配置走 */ }
    Avatar.init($('#avatarStage'), window.MYBOT_AVATAR_CONFIG || {}, server);
    applyMode(localStorage.getItem(MODE_KEY) || 'companion', false);
  })();
})();
