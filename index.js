// MyBot ⇄ Minecraft 桥接器（唯一入口，mc启动.bat 运行的就是它）
//
// 链路：MyBot 中转 ws://<MyBot>/ws/minecraft?role=bridge  ⇄  本程序（mineflayer 机器人）  ⇄  Minecraft 服务器
//
// 连接地址：
//   MYBOT_WS_URL   MyBot 中转地址，默认 ws://127.0.0.1:8000/ws/minecraft
//   MYBOT_TOKEN    MyBot 管理令牌。桥接器和 MyBot 不在同一台电脑时必须填（见 config/.env 的 MYBOT_ADMIN_TOKEN）
// 服务器地址：默认使用 MyBot 下发的 agents.yaml → minecraft 段（控制台「Minecraft」页可改，保存后自动重新进服）；
//   也可以用环境变量强制覆盖：MC_HOST / MC_PORT / MC_USER / MC_AUTH（offline | microsoft）/ MC_VERSION
// 其它：VIEWER_PORT（第一人称网页查看器端口，默认 3000；设为 0 关闭）

const mineflayer = require('mineflayer');
const WebSocket = require('ws');
const Vec3 = require('vec3');

let pathfinderLib = null;
try { pathfinderLib = require('mineflayer-pathfinder'); } catch (e) { console.log('ℹ️ 未安装 mineflayer-pathfinder，move_to 不可用'); }
let viewerLib = null;
try { viewerLib = require('prismarine-viewer'); } catch (e) { /* 可选 */ }

// ===== 配置 =====
function buildWsUrl() {
  const u = new URL(process.env.MYBOT_WS_URL || 'ws://127.0.0.1:8000/ws/minecraft');
  u.searchParams.set('role', 'bridge');
  if (process.env.MYBOT_TOKEN) u.searchParams.set('token', process.env.MYBOT_TOKEN);
  return u.toString();
}
const WS_URL = buildWsUrl();
const ENV_OVERRIDE = {
  host: process.env.MC_HOST, port: process.env.MC_PORT ? parseInt(process.env.MC_PORT) : undefined,
  username: process.env.MC_USER, auth: process.env.MC_AUTH, version: process.env.MC_VERSION,
};
const DEFAULTS = { host: '127.0.0.1', port: 25565, username: 'MyBot_AI', auth: 'offline',
  version: undefined, reconnect_delay: 10, command_output_wait: 1.5 };
const viewerPort = process.env.VIEWER_PORT === undefined ? 3000 : parseInt(process.env.VIEWER_PORT);

let mcConfig = null;       // 当前使用的服务器配置
let bot = null;
let botReady = false;
let reconnectTimer = null;
let viewerStarted = false;

function effectiveConfig(fromServer) {
  const c = { ...DEFAULTS, ...(fromServer || {}) };
  for (const [k, v] of Object.entries(ENV_OVERRIDE)) if (v !== undefined && v !== '' && !Number.isNaN(v)) c[k] = v;
  c.port = parseInt(c.port) || 25565;
  return c;
}

// ===== 与 MyBot 中转的连接（自动重连） =====
let ws = null;
let wsDelay = 1000;

function send(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(obj));
    return true;
  }
  return false;
}

function reportStatus(state, detail = '') {
  const server = mcConfig ? `${mcConfig.host}:${mcConfig.port}` : '';
  console.log(`[状态] ${state}${detail ? '：' + detail : ''}`);
  send({ type: 'bot_status', state, detail: String(detail || ''), username: mcConfig?.username || '', server });
}

function connectMyBot() {
  console.log(`🔌 连接 MyBot 中转 ${WS_URL.replace(/token=[^&]+/, 'token=***')} ...`);
  ws = new WebSocket(WS_URL);
  ws.on('open', () => {
    console.log('✅ 已连接 MyBot 中转');
    wsDelay = 1000;
    if (bot) reportStatus(botReady ? 'spawn' : 'login');
    // 3 秒内没收到 MyBot 下发的配置（旧版 MyBot），就用环境变量/默认值进服
    setTimeout(() => { if (!mcConfig) applyConfig({}); }, 3000);
  });
  ws.on('message', (data) => {
    let msg;
    try { msg = JSON.parse(data); } catch (e) { console.log('⚠️ 收到无法解析的消息'); return; }
    handleRequest(msg).catch((err) => {
      console.error('执行请求出错:', err);
      if (msg && msg.id) send({ type: 'result', id: msg.id, success: false, error: String(err.message || err) });
    });
  });
  ws.on('close', (code) => {
    console.log(`⚠️ 与 MyBot 中转断开（${code}），${Math.round(wsDelay / 1000)} 秒后重连；机器人继续留在服务器`);
    setTimeout(connectMyBot, wsDelay);
    wsDelay = Math.min(30000, wsDelay * 2);
  });
  ws.on('error', (err) => {
    // 401/403 通常是跨机器连接没有带令牌
    console.log('❌ MyBot 中转连接错误:', err.message, err.message.includes('403') ? '（不在同一台电脑时请设置 MYBOT_TOKEN）' : '');
  });
}

// ===== Minecraft 机器人 =====
function applyConfig(fromServer) {
  const next = effectiveConfig(fromServer);
  if (mcConfig && JSON.stringify(next) === JSON.stringify(mcConfig) && bot) return;
  const changed = !!mcConfig;
  mcConfig = next;
  if (changed && bot) {
    console.log('🔁 服务器配置已更新，重新进服...');
    destroyBot('配置已更新');
  }
  createBot();
}

function destroyBot(reason) {
  if (!bot) return;
  const b = bot;
  bot = null; botReady = false;
  try { b.removeAllListeners('end'); b.quit(reason); } catch (e) { /* ignore */ }
}

function scheduleReconnect(reason) {
  botReady = false;
  if (reconnectTimer) return;
  const delay = (parseFloat(mcConfig?.reconnect_delay) || 10) * 1000;
  console.log(`⏳ ${delay / 1000} 秒后重新进服（原因：${reason}）`);
  reconnectTimer = setTimeout(() => { reconnectTimer = null; createBot(); }, delay);
}

function createBot() {
  if (bot) return;
  const c = mcConfig;
  console.log(`🎮 正在进入 ${c.host}:${c.port}，用户名 ${c.username}，认证 ${c.auth}${c.version ? '，版本 ' + c.version : ''}`);
  reportStatus('connecting', `${c.host}:${c.port}`);
  const b = mineflayer.createBot({ host: c.host, port: c.port, username: c.username, auth: c.auth,
    version: c.version || false });
  bot = b;
  if (pathfinderLib) b.loadPlugin(pathfinderLib.pathfinder);

  b.on('login', () => reportStatus('login'));
  b.once('spawn', () => {
    botReady = true;
    reportStatus('spawn', `已进入服务器，游戏模式 ${b.game?.gameMode || '?'}`);
    send({ type: 'ready', message: '已进服' });   // 兼容旧版适配器
    send({ type: 'gamemode_update', gamemode: b.game?.gameMode });
    if (viewerLib && viewerPort > 0 && !viewerStarted) {
      try {
        viewerLib.mineflayer(b, { port: viewerPort, firstPerson: true });
        viewerStarted = true;
        console.log(`🌐 第一人称查看器: http://localhost:${viewerPort}`);
      } catch (e) { console.log('查看器启动失败:', e.message); }
    }
  });
  b.on('game', () => send({ type: 'gamemode_update', gamemode: b.game?.gameMode }));
  b.on('chat', (username, message) => {
    if (username === b.username) return;
    send({ type: 'chat', username, message });
  });
  b.on('playerJoined', (p) => { if (p.username !== b.username) send({ type: 'player_joined', username: p.username }); });
  b.on('playerLeft', (p) => send({ type: 'player_left', username: p.username }));
  b.on('kicked', (reason) => reportStatus('kicked', typeof reason === 'string' ? reason : JSON.stringify(reason)));
  b.on('error', (err) => reportStatus('error', err.message || String(err)));
  b.on('end', (reason) => {
    if (bot === b) bot = null;
    reportStatus('end', reason || '连接结束');
    scheduleReconnect(reason || '连接结束');
  });
}

// 定期上报状态
setInterval(() => {
  if (!bot || !botReady || !bot.entity) return;
  const p = bot.entity.position;
  send({ type: 'ai_position', position: [p.x, p.y, p.z], yaw: bot.entity.yaw, pitch: bot.entity.pitch });
  const players = Object.values(bot.players).filter((pl) => pl.username !== bot.username);
  send({ type: 'nearby_players', players: players.map((pl) => ({
    name: pl.username, position: pl.entity ? [pl.entity.position.x, pl.entity.position.y, pl.entity.position.z] : null })) });
  send({ type: 'health_update', health: bot.health, food: bot.food });
  send({ type: 'inventory_update', inventory: bot.inventory.items().map((i) => ({ name: i.name, count: i.count })),
    equipment: { mainhand: bot.heldItem ? bot.heldItem.name : 'empty' } });
}, 2000);

// 收集指令执行后服务器回给机器人的消息（“权限不足”“Teleported …”等）
function collectOutput(seconds) {
  return new Promise((resolve) => {
    const lines = [];
    // 只收系统消息（指令回显），不收玩家聊天
    const onMsg = (msg, position) => { if (position === 'system') lines.push(String(msg)); };
    bot.on('messagestr', onMsg);
    setTimeout(() => { if (bot) bot.removeListener('messagestr', onMsg); resolve(lines.slice(0, 20)); }, seconds * 1000);
  });
}

function needBot() {
  if (!bot || !botReady) throw new Error('机器人未在服务器中');
}

// ===== 处理来自 MyBot 的请求，每个带 id 的请求都回一个 result =====
async function handleRequest(msg) {
  if (!msg || typeof msg !== 'object') return;
  const reply = (success, extra = {}) => { if (msg.id) send({ type: 'result', id: msg.id, success, ...extra }); };

  switch (msg.type) {
    case 'config':
      applyConfig(msg.minecraft || {});
      return;
    case 'ping':
      reply(true, { data: { bot_online: botReady } });
      return;
    case 'send_chat': {
      needBot();
      const text = String(msg.message || '').slice(0, 256);
      if (!text) throw new Error('消息为空');
      bot.chat(text);
      reply(true, { data: { sent: text } });
      return;
    }
    case 'send_command': {
      needBot();
      const cmd = String(msg.command || '').trim().replace(/^\/+/, '');
      if (!cmd) throw new Error('指令为空');
      const wait = parseFloat(mcConfig?.command_output_wait) || 1.5;
      const outputP = collectOutput(wait);
      bot.chat('/' + cmd);
      const output = await outputP;
      // 常见的失败回显：没有权限、未知指令
      const failed = output.find((l) => /permission|unknown command|没有权限|未知|incorrect argument|无法/i.test(l));
      if (failed) reply(false, { error: `服务器拒绝：${failed}`, data: { output } });
      else reply(true, { data: { output } });
      return;
    }
    case 'tell': {
      needBot();
      bot.whisper(String(msg.player), String(msg.message || '').slice(0, 200));
      reply(true);
      return;
    }
    case 'move_to': {
      needBot();
      if (!pathfinderLib) throw new Error('桥接器未安装 mineflayer-pathfinder');
      const { goals, Movements } = pathfinderLib;
      bot.pathfinder.setMovements(new Movements(bot));
      const goal = new goals.GoalNear(Math.floor(msg.x), Math.floor(msg.y), Math.floor(msg.z), 1);
      const dist = bot.entity.position.distanceTo(new Vec3(msg.x, msg.y, msg.z));
      bot.pathfinder.setGoal(goal);
      // 只汇报“已出发”，不假装已经到达；到达/失败另行发 move_done
      bot.once('goal_reached', () => send({ type: 'move_done', success: true }));
      bot.once('path_update', (r) => { if (r.status === 'noPath') send({ type: 'move_done', success: false, error: '找不到路径' }); });
      reply(true, { data: { started: true, distance: Math.round(dist) } });
      return;
    }
    case 'break_block': {
      needBot();
      const block = bot.blockAt(new Vec3(msg.x, msg.y, msg.z));
      if (!block || block.name === 'air') throw new Error('该位置没有方块');
      if (!bot.canDigBlock(block)) throw new Error(`够不到或无法挖掘 ${block.name}`);
      await bot.dig(block);
      reply(true, { data: { block: block.name } });
      return;
    }
    case 'place_block': {
      needBot();
      const item = bot.inventory.items().find((i) => i.name === msg.block);
      if (!item) throw new Error(`背包里没有 ${msg.block}`);
      // 放在 (x, y, z) 处：以下方方块为参照面
      const ref = bot.blockAt(new Vec3(msg.x, msg.y - 1, msg.z));
      if (!ref || ref.name === 'air') throw new Error('目标位置下方没有可依附的方块');
      await bot.equip(item, 'hand');
      await bot.placeBlock(ref, new Vec3(0, 1, 0));
      reply(true, { data: { block: msg.block } });
      return;
    }
    case 'equip_item': {
      needBot();
      const it = bot.inventory.items().find((i) => i.name === msg.item);
      if (!it) throw new Error(`背包里没有 ${msg.item}`);
      await bot.equip(it, 'hand');
      reply(true, { data: { item: it.name } });
      return;
    }
    default:
      if (msg.id) reply(false, { error: '桥接器不支持的指令: ' + msg.type });
      else console.log('未知指令:', msg.type);
  }
}

process.on('uncaughtException', (err) => console.error('未捕获的异常（已忽略，桥接器继续运行）:', err));
process.on('unhandledRejection', (err) => console.error('未处理的 Promise 拒绝:', err));

connectMyBot();
