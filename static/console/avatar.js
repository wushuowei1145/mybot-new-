/*
 * MyBot 控制台 · 虚拟形象舞台
 * ------------------------------------------------------------------
 * - 没配置模型时显示"占位槽"，同一套呼吸/眨眼/视线/口型状态机照常运行，驱动占位槽上的读数和动画；
 * - 配置了模型时按需加载 PIXI + pixi-live2d-display + Cubism Core，并在每帧 beforeModelUpdate
 *   阶段把状态机的值写进模型参数（覆盖在模型自带动作之上）。
 *
 * 对外接口（window.Avatar）：
 *   Avatar.init(stageEl, config, serverLive2d)  初始化
 *   Avatar.setState('idle'|'listening'|'thinking'|'speaking')
 *   Avatar.speak(text)          按文本长度模拟口型，并按关键词切表情
 *   Avatar.react(kind)          'nod' | 'poke' | 'surprise' 小幅反应
 *   Avatar.setMouthLevel(v)     外部（如 TTS 音量分析）直接驱动口型，传 null 交还给模拟口型
 *   Avatar.setMode('companion'|'work')
 *   Avatar.lookAt(nx, ny)       主动看向舞台内某点（-1~1），传 null 恢复鼠标跟随
 */
(function () {
  'use strict';

  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const lerp = (a, b, t) => a + (b - a) * t;
  const rand = (a, b) => a + Math.random() * (b - a);

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      if (!src) return reject(new Error('运行库地址为空'));
      if (document.querySelector(`script[data-src="${src}"]`)) return resolve();
      const s = document.createElement('script');
      s.src = src; s.async = false; s.dataset.src = src;
      s.onload = () => resolve();
      s.onerror = () => reject(new Error('运行库加载失败：' + src));
      document.head.appendChild(s);
    });
  }

  // 解析最终模型地址：agents.yaml 的 live2d 段优先，其次 avatar.config.js
  function resolveModel(cfg, server) {
    const out = { url: (cfg.model && cfg.model.url) || '', layout: Object.assign({}, cfg.layout) };
    if (server && server.enabled && (server.model_path || server.model_url)) {
      let p = String(server.model_url || server.model_path).trim().replace(/\\/g, '/');
      if (!/\.model3?\.json$/i.test(p)) {
        const name = String(server.model_name || '').trim();
        if (!name) return Object.assign(out, { error: 'agents.yaml 里 live2d.model_path 是文件夹，但没填 model_name' });
        p = p.replace(/\/?$/, '/') + name + '.model3.json';
      }
      if (!/^(https?:)?\//.test(p)) p = '/' + p.replace(/^\.?\//, '');
      out.url = p;
      if (server.scale != null && server.scale !== '') out.layout.scale = Number(server.scale) || out.layout.scale;
      if (server.x_offset != null && server.x_offset !== '') out.layout.offsetX = Number(server.x_offset) || 0;
      if (server.y_offset != null && server.y_offset !== '') out.layout.offsetY = Number(server.y_offset) || 0;
    }
    return out;
  }

  class AvatarController {
    constructor() {
      this.cfg = null; this.el = null; this.state = 'idle'; this.mode = 'companion';
      this.t = 0; this.last = performance.now();
      // 视线
      this.gx = 0; this.gy = 0; this.tgx = 0; this.tgy = 0;
      this.pointerAt = 0; this.forcedLook = null;
      // 眨眼
      this.eye = 1; this.nextBlink = rand(1.5, 3); this.blinkPhase = -1; this.blinkQueue = 0;
      // 口型
      this.mouth = 0; this.speakUntil = 0; this.speakStart = 0; this.externalMouth = null;
      // 反应（弹簧）
      this.impY = 0; this.impZ = 0; this.impVY = 0; this.impVZ = 0;
      this.breathV = 0;
      this.emotionUntil = 0; this.emotion = null;
      // Live2D
      this.app = null; this.model = null; this.kind = 'placeholder'; this.ver = 4; this.layout = null;
    }

    async init(stageEl, cfg, server) {
      this.el = stageEl; this.cfg = cfg || {};
      this.canvasHost = stageEl.querySelector('[data-avatar-canvas]');
      this.readout = stageEl.querySelector('[data-avatar-readout]');
      this.statusEl = stageEl.querySelector('[data-avatar-status]');
      this.bindPointer();
      this.loop = this.loop.bind(this);
      requestAnimationFrame(this.loop);

      const resolved = resolveModel(this.cfg, server);
      this.layout = resolved.layout;
      if (resolved.error) return this.setPlaceholder('error', resolved.error);
      if (!resolved.url) return this.setPlaceholder('empty');
      try {
        this.setPlaceholder('loading', resolved.url);
        await this.loadLive2D(resolved.url);
        this.el.dataset.avatar = 'live2d';
        this.kind = 'live2d';
      } catch (e) {
        console.error('[Avatar]', e);
        this.destroyLive2D();
        this.setPlaceholder('error', (e && e.message) || String(e));
      }
    }

    setPlaceholder(kind, detail) {
      this.el.dataset.avatar = kind;
      const msg = {
        empty: '模型未接入 · 在 avatar.config.js 设置 model.url 后刷新',
        loading: '正在载入模型…',
        error: '模型载入失败：' + (detail || ''),
      }[kind] || '';
      if (this.statusEl) this.statusEl.textContent = msg;
    }

    // ---------------- Live2D ----------------
    async loadLive2D(url) {
      const rt = this.cfg.runtime || {};
      let ver = (this.cfg.model && this.cfg.model.cubismVersion) || 'auto';
      if (ver === 'auto') ver = /\.model3\.json$/i.test(url) ? 4 : (/\.model\.json$/i.test(url) ? 2 : 4);
      this.ver = Number(ver) === 2 ? 2 : 4;
      if (this.ver === 2) this.params = Object.assign({}, this.cfg.params, this.cfg.params2);
      else this.params = Object.assign({}, this.cfg.params);

      // 先确认模型文件真的存在，给出清楚的报错
      const head = await fetch(url, { method: 'GET', cache: 'no-cache' }).catch(() => null);
      if (!head || !head.ok) throw new Error(`找不到模型文件 ${url}（HTTP ${head ? head.status : '网络错误'}）`);

      if (this.ver === 4) await loadScript(rt.cubismCore);
      else await loadScript(rt.cubism2Core);
      await loadScript(rt.pixi);
      await loadScript(this.ver === 4 ? rt.display4 : rt.display2);
      const PIXI = window.PIXI;
      if (!PIXI || !PIXI.live2d) throw new Error('pixi-live2d-display 未就绪');

      const host = this.canvasHost;
      const app = new PIXI.Application({
        backgroundAlpha: 0, antialias: true, autoDensity: true,
        resolution: Math.min(window.devicePixelRatio || 1, 2),
        width: host.clientWidth || 400, height: host.clientHeight || 600,
      });
      host.appendChild(app.view);
      this.app = app;

      const model = await PIXI.live2d.Live2DModel.from(url, { autoInteract: true, autoUpdate: true });
      this.model = model;
      app.stage.addChild(model);
      const L = this.layout;
      model.anchor.set(L.anchorX != null ? L.anchorX : 0.5, L.anchorY != null ? L.anchorY : 0.5);
      this.baseW = model.width / model.scale.x; this.baseH = model.height / model.scale.y;

      const im = model.internalModel;
      // 关掉模型自带的眨眼/呼吸/鼠标跟随，避免与控制台状态机叠加
      try { if (this.cfg.blink && this.cfg.blink.custom && this.ver === 4) im.eyeBlink = undefined; } catch (_) {}
      try { if (this.cfg.breath && this.cfg.breath.enabled && im.breath && im.breath.setParameters) im.breath.setParameters([]); } catch (_) {}
      im.on('beforeModelUpdate', () => this.applyToModel());

      model.on('hit', (areas) => this.onHit(areas));
      this.relayout();
      this.ro = new ResizeObserver(() => this.relayout());
      this.ro.observe(host);
      this.playState(this.state);
    }

    destroyLive2D() {
      try { this.ro && this.ro.disconnect(); } catch (_) {}
      try { this.app && this.app.destroy(true, { children: true }); } catch (_) {}
      this.app = null; this.model = null;
      if (this.canvasHost) this.canvasHost.innerHTML = '';
    }

    relayout() {
      if (!this.app || !this.model) return;
      const host = this.canvasHost, w = host.clientWidth, h = host.clientHeight;
      if (!w || !h) return;
      this.app.renderer.resize(w, h);
      const L = this.layout;
      let s = L.fitHeight ? (h * L.fitHeight) / this.baseH : 1;
      s *= L.scale || 1;
      if (this.mode === 'work') s *= L.workScale || 1;
      this.model.scale.set(s);
      this.model.position.set(w * 0.5 + (L.offsetX || 0), h * 0.5 + (L.offsetY || 0));
    }

    setParam(key, v, add) {
      const id = this.params && this.params[key];
      if (!id) return;
      const cm = this.model.internalModel.coreModel;
      try {
        if (this.ver === 4) {
          if (add) cm.addParameterValueById(id, v); else cm.setParameterValueById(id, v);
        } else {
          if (add) cm.addToParamFloat(id, v); else cm.setParamFloat(id, v);
        }
      } catch (_) { /* 模型没有这个参数时忽略 */ }
    }

    applyToModel() {
      const c = this.cfg, g = c.gaze || {}, b = c.breath || {};
      const br = this.breathV; // -1..1
      if (b.enabled !== false) {
        this.setParam('breath', (br * 0.5 + 0.5) * (b.amount != null ? b.amount : 1));
        this.setParam('bodyAngleY', br * (b.bodySway || 0), true);
        this.setParam('angleY', br * (b.headSway || 0), true);
      }
      if (g.enabled !== false) {
        this.setParam('angleX', this.gx * (g.headRange || 0), true);
        this.setParam('angleY', this.gy * (g.headRange || 0) + this.impY, true);
        this.setParam('bodyAngleX', this.gx * (g.bodyRange || 0), true);
        this.setParam('eyeBallX', this.gx * (g.eyeRange || 1));
        this.setParam('eyeBallY', this.gy * (g.eyeRange || 1));
      }
      this.setParam('angleZ', this.impZ, true);
      if (!c.blink || c.blink.custom !== false) {
        this.setParam('eyeLOpen', this.eye);
        this.setParam('eyeROpen', this.eye);
      }
      if (this.mouth > 0.01 || this.state === 'speaking') this.setParam('mouthOpen', this.mouth);
    }

    onHit(areas) {
      const map = this.cfg.hitAreas || {};
      for (const a of areas || []) {
        const r = map[a];
        if (r) { this.playEntry(r); }
      }
      this.react('poke');
    }

    playEntry(entry) {
      if (!entry || !this.model) return;
      try { if (entry.motion) this.model.motion(entry.motion); } catch (_) {}
      try { if (entry.expression) this.model.expression(entry.expression); } catch (_) {}
    }

    playState(state) {
      const e = (this.cfg.states || {})[state];
      if (e) this.playEntry(e);
    }

    // ---------------- 状态机 ----------------
    bindPointer() {
      const onMove = (ev) => {
        const r = this.el.getBoundingClientRect();
        if (!r.width) return;
        // 以舞台上方 1/3（大致头部位置）为视线中心
        const cx = r.left + r.width / 2, cy = r.top + r.height * 0.33;
        const span = Math.max(r.width, r.height) * 0.9;
        this.tgx = clamp((ev.clientX - cx) / span * 2, -1, 1);
        this.tgy = clamp(-(ev.clientY - cy) / span * 2, -1, 1);
        this.pointerAt = this.t;
      };
      window.addEventListener('pointermove', onMove, { passive: true });
      this.el.addEventListener('pointerdown', () => { if (!this.model) this.react('poke'); });
    }

    setState(s) {
      if (this.state === s) return;
      this.state = s; this.el.dataset.state = s;
      this.playState(s);
    }

    setMode(m) { this.mode = m; this.relayout(); }

    lookAt(nx, ny) { this.forcedLook = nx == null ? null : [clamp(nx, -1, 1), clamp(ny || 0, -1, 1)]; }

    setMouthLevel(v) { this.externalMouth = v == null ? null : clamp(v, 0, 1); }

    speak(text) {
      const ls = this.cfg.lipSync || {};
      const n = (text || '').replace(/\s+/g, '').length;
      const dur = clamp(n / (ls.charsPerSecond || 7), ls.minDuration || 1, ls.maxDuration || 14);
      this.speakStart = this.t; this.speakUntil = this.t + dur;
      this.setState('speaking');
      this.react('nod');
      this.detectEmotion(text);
    }

    detectEmotion(text) {
      const list = this.cfg.emotions || [];
      for (const e of list) {
        if ((e.keywords || []).some((k) => k && text && text.indexOf(k) >= 0)) {
          this.emotion = e.keywords[0];
          this.emotionUntil = this.t + (this.cfg.emotionHoldSeconds || 6);
          this.el.dataset.emotion = e.keywords[0];
          this.playEntry(e);
          return;
        }
      }
    }

    react(kind) {
      if (kind === 'nod') this.impVY -= 28;
      else if (kind === 'poke') { this.impVZ += rand(-1, 1) > 0 ? 40 : -40; this.impVY += 12; this.nextBlink = 0; }
      else if (kind === 'surprise') { this.impVY += 30; this.eye = 1; }
      this.el.classList.remove('is-react'); void this.el.offsetWidth; this.el.classList.add('is-react');
    }

    stepBlink(dt) {
      const b = this.cfg.blink || {};
      const tc = b.closeTime || 0.07, th = b.holdTime || 0.04, to = b.openTime || 0.13;
      if (this.blinkPhase < 0) {
        this.nextBlink -= dt;
        // 思考时眨得更少、说话时略多，显得更"活"
        if (this.nextBlink <= 0) { this.blinkPhase = 0; }
        this.eye = lerp(this.eye, this.state === 'thinking' ? 0.82 : 1, 0.2);
        return;
      }
      this.blinkPhase += dt;
      const p = this.blinkPhase;
      if (p < tc) this.eye = 1 - p / tc;
      else if (p < tc + th) this.eye = 0;
      else if (p < tc + th + to) this.eye = (p - tc - th) / to;
      else {
        this.eye = 1; this.blinkPhase = -1;
        if (this.blinkQueue > 0) { this.blinkQueue--; this.nextBlink = 0.08; }
        else {
          if (Math.random() < (b.doubleBlinkChance || 0)) this.blinkQueue = 1;
          const k = this.state === 'thinking' ? 1.5 : this.state === 'speaking' ? 0.8 : 1;
          this.nextBlink = rand(b.intervalMin || 2.2, b.intervalMax || 6) * k;
        }
      }
    }

    loop(now) {
      const dt = Math.min(0.05, (now - this.last) / 1000); this.last = now; this.t += dt;
      const c = this.cfg || {}, g = c.gaze || {}, b = c.breath || {};

      // 呼吸
      const period = b.period || 3.6;
      const ph = (this.t / period) * Math.PI * 2;
      this.breathV = Math.sin(ph) * 0.85 + Math.sin(ph * 2 + 1.3) * 0.15;

      // 视线目标：强制 > 状态 > 鼠标 > 回正
      let tx = this.tgx, ty = this.tgy;
      if (this.t - this.pointerAt > (g.idleReturn || 2.5)) {
        // 闲置时缓慢游移，避免死盯
        tx = Math.sin(this.t * 0.31) * 0.18; ty = Math.sin(this.t * 0.23 + 1) * 0.1;
      }
      if (this.state === 'thinking') { tx = 0.35 + Math.sin(this.t * 0.7) * 0.1; ty = 0.45; }
      if (this.state === 'listening') { tx = lerp(tx, 0.5, 0.6); ty = lerp(ty, -0.1, 0.6); }
      if (this.forcedLook) { tx = this.forcedLook[0]; ty = this.forcedLook[1]; }
      const sm = g.smoothing || 0.12;
      const k = 1 - Math.pow(1 - sm, dt * 60);
      this.gx = lerp(this.gx, tx, k); this.gy = lerp(this.gy, ty, k);

      this.stepBlink(dt);

      // 口型
      if (this.externalMouth != null) {
        this.mouth = lerp(this.mouth, this.externalMouth, 0.5);
      } else if (this.t < this.speakUntil) {
        const st = this.t - this.speakStart;
        const syl = Math.abs(Math.sin(st * 10.5)) * (0.55 + 0.45 * Math.sin(st * 3.3 + 0.7));
        const env = Math.min(1, st * 6) * Math.min(1, (this.speakUntil - this.t) * 4);
        this.mouth = lerp(this.mouth, clamp(syl * env * ((c.lipSync || {}).gain || 0.9), 0, 1), 0.45);
      } else {
        this.mouth = lerp(this.mouth, 0, 0.3);
        if (this.state === 'speaking') this.setState('idle');
      }

      // 反应弹簧
      const spring = (x, v) => { v += (-x * 120 - v * 14) * dt; x += v * dt; return [x, v]; };
      [this.impY, this.impVY] = spring(this.impY, this.impVY);
      [this.impZ, this.impVZ] = spring(this.impZ, this.impVZ);

      if (this.emotion && this.t > this.emotionUntil) { this.emotion = null; delete this.el.dataset.emotion; }

      // 驱动占位槽的视觉（也给模型模式下的光效用）
      const st = this.el.style;
      st.setProperty('--av-breath', (this.breathV * 0.5 + 0.5).toFixed(3));
      st.setProperty('--av-eye', this.eye.toFixed(3));
      st.setProperty('--av-mouth', this.mouth.toFixed(3));
      st.setProperty('--av-gx', this.gx.toFixed(3));
      st.setProperty('--av-gy', this.gy.toFixed(3));
      st.setProperty('--av-tilt', this.impZ.toFixed(2) + 'deg');
      st.setProperty('--av-nod', this.impY.toFixed(2) + 'px');
      if (this.readout && (this.t * 10 | 0) !== this._ro) {
        this._ro = this.t * 10 | 0;
        this.readout.textContent =
          `STATE ${this.state.toUpperCase().padEnd(9)} BREATH ${(this.breathV * 0.5 + 0.5).toFixed(2)}  EYE ${this.eye.toFixed(2)}  MOUTH ${this.mouth.toFixed(2)}  GAZE ${this.gx >= 0 ? '+' : ''}${this.gx.toFixed(2)},${this.gy >= 0 ? '+' : ''}${this.gy.toFixed(2)}`;
      }
      requestAnimationFrame(this.loop);
    }
  }

  const ctl = new AvatarController();
  window.Avatar = {
    init: (el, cfg, server) => ctl.init(el, cfg, server),
    setState: (s) => ctl.setState(s),
    speak: (t) => ctl.speak(t),
    react: (k) => ctl.react(k),
    setMouthLevel: (v) => ctl.setMouthLevel(v),
    setMode: (m) => ctl.setMode(m),
    lookAt: (x, y) => ctl.lookAt(x, y),
    get model() { return ctl.model; },
    get kind() { return ctl.kind; },
  };
})();
