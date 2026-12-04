# web_server.py
import os
import yaml
import json
import zipfile
import shutil
import tempfile
import importlib
import asyncio
import threading
from datetime import datetime
from pathlib import Path
from fastapi import FastAPI, Request, File, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from core.bot import Bot

# ===== 强制 UTF-8 输出 =====
import sys
import io
if sys.stdout.encoding != 'utf-8':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')

# ===== OSC 依赖 =====
from pythonosc import osc_server, dispatcher

app = FastAPI(title="MyBot 控制面板")

# ===== 鉴权：除只读展示资源外，所有页面 / API / WebSocket 都需要管理令牌 =====
from core.auth import AuthMiddleware, LOGIN_PAGE, get_admin_token, session_cookie_header, verify_login_token
get_admin_token()
app.add_middleware(AuthMiddleware)
CONFIG_PATH = Path("config/agents.yaml")
log_messages = []
bot: Bot = None

os.makedirs("static", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")

stats = {
    "total_messages": 0,
    "tool_calls": 0,
    "start_time": datetime.now().isoformat(),
    "daily_messages": {},
    "total_tokens": 0
}

PROVIDERS = {
    "deepseek": {"name": "DeepSeek", "api_base": "https://api.deepseek.com/v1", "models": ["deepseek-chat", "deepseek-reasoner"]},
    "openai": {"name": "OpenAI", "api_base": "https://api.openai.com/v1", "models": ["gpt-3.5-turbo", "gpt-4o", "gpt-4-turbo"]},
    "qwen": {"name": "通义千问", "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1", "models": ["qwen-plus", "qwen-max"]},
    "custom": {"name": "自定义", "api_base": "", "models": []}
}

# ===== main.py 注入 =====
def set_bot_instance(bot_instance: Bot):
    global bot
    bot = bot_instance
    print("● Bot 实例已注入到 web_server")

def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)

def save_config(data: dict):
    # 先写临时文件再替换，避免写到一半崩溃留下损坏的配置
    tmp_path = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, allow_unicode=True, default_flow_style=False)
    os.replace(tmp_path, CONFIG_PATH)


# ===== 配置脱敏与合并 =====
SECRET_MASK = "********"
_SECRET_HINTS = ("key", "cookie", "token", "secret", "password", "sessdata")


def _is_secret_field(name) -> bool:
    n = str(name).lower()
    return any(h in n for h in _SECRET_HINTS)


def mask_secrets(obj):
    """返回给前端的配置：密钥类字段只显示占位符，不下发明文。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if _is_secret_field(k) and isinstance(v, str) and v:
                out[k] = SECRET_MASK
            else:
                out[k] = mask_secrets(v)
        return out
    if isinstance(obj, list):
        return [mask_secrets(v) for v in obj]
    return obj


def merge_config(old, new):
    """
    把前端提交的（可能只是部分的）配置合并进现有配置：
    - 字典递归合并，前端没提交的键保持原值（不会再把 minecraft / memory / B 站房间号等清空）；
    - 值为占位符 ******** 的密钥字段保持原值；
    - 列表和普通值直接替换。
    """
    if not isinstance(old, dict) or not isinstance(new, dict):
        return new
    merged = dict(old)
    for k, v in new.items():
        if v == SECRET_MASK and _is_secret_field(k):
            continue
        if isinstance(v, dict) and isinstance(old.get(k), dict):
            merged[k] = merge_config(old[k], v)
        else:
            merged[k] = v
    return merged

# ============================================================
# VMC OSC → WebSocket 中继
# ============================================================
class VMCConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: dict):
        for conn in self.active_connections:
            try:
                await conn.send_json(message)
            except Exception:
                pass

vmc_manager = VMCConnectionManager()
vmc_main_loop = None

def handle_vmc_osc(address: str, *args):
    if not address.startswith("/VMC/Ext"):
        return
    data = None
    if address == "/VMC/Ext/Bone/Pos" and len(args) >= 8:
        bone_name, px, py, pz, qx, qy, qz, qw = args[:8]
        data = {
            "type": "bone",
            "name": bone_name,
            "position": [px, py, pz],
            "rotation": [qx, qy, qz, qw]
        }
    elif address == "/VMC/Ext/Blend/Val" and len(args) >= 2:
        name, weight = args[0], args[1]
        data = {
            "type": "blendshape",
            "name": name,
            "weight": weight
        }
    if data and vmc_main_loop:
        asyncio.run_coroutine_threadsafe(vmc_manager.broadcast(data), vmc_main_loop)

def start_vmc_osc_server():
    # 此中继用于接收外部动捕数据并转发给网页 VRM 预览（/ws/vmc），
    # 与「发送给 Warudo」是两条独立链路。端口必须与 Warudo 的 VMC 接收
    # 端口（默认 39539）错开，否则两者抢占同一端口，Warudo 收不到数据。
    try:
        relay_port = int(load_config().get("vmc", {}).get("relay_port", 39540))
    except Exception:
        relay_port = 39540
    disp = dispatcher.Dispatcher()
    disp.set_default_handler(handle_vmc_osc)
    try:
        server = osc_server.BlockingOSCUDPServer(("0.0.0.0", relay_port), disp)
    except OSError as e:
        print(f"! VMC 中继监听端口 {relay_port} 失败: {e}")
        return
    print(f"● VMC OSC Server listening on port {relay_port} (UDP)")
    server.serve_forever()

@app.on_event("startup")
async def startup_vmc():
    global vmc_main_loop
    vmc_main_loop = asyncio.get_event_loop()
    thread = threading.Thread(target=start_vmc_osc_server, daemon=True)
    thread.start()
    print("◉ VMC OSC Relay 已启动")

@app.websocket("/ws/vmc")
async def websocket_vmc_relay(websocket: WebSocket):
    await vmc_manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        vmc_manager.disconnect(websocket)

# ============================================================
# Minecraft 桥接 WebSocket 和连接管理
# ============================================================
from core.minecraft_hub import MinecraftHub


def _minecraft_config() -> dict:
    try:
        return (load_config() or {}).get("minecraft", {}) or {}
    except Exception:
        return {}


# 中转：Node 桥接器用 ?role=bridge 连接，Python 适配器用 ?role=adapter 连接，消息双向转发
mc_hub = MinecraftHub(config_provider=_minecraft_config)


@app.websocket("/ws/minecraft")
async def websocket_minecraft(websocket: WebSocket):
    await websocket.accept()
    await mc_hub.handle(websocket, websocket.query_params.get("role", "bridge"))

# ============================================================
# 虚拟形象控制 API
# ============================================================
avatar_state = {
    "expression": "neutral",
    "mouth_open": 0.0,
    "is_talking": False,
    "position_x": 0,
    "position_y": 0,
    "scale": 1.0,
    "animation": "idle"
}

@app.post("/api/avatar/control")
async def set_avatar_control(request: Request):
    global avatar_state
    data = await request.json()
    if "expression" in data:
        avatar_state["expression"] = data["expression"]
    if "mouth_open" in data:
        avatar_state["mouth_open"] = max(0.0, min(1.0, float(data["mouth_open"])))
    if "is_talking" in data:
        avatar_state["is_talking"] = data["is_talking"]
    if "position_x" in data:
        avatar_state["position_x"] = data["position_x"]
    if "position_y" in data:
        avatar_state["position_y"] = data["position_y"]
    if "scale" in data:
        avatar_state["scale"] = data["scale"]
    if "animation" in data:
        avatar_state["animation"] = data["animation"]
    return {"status": "ok"}

@app.get("/api/avatar/state")
async def get_avatar_state():
    return avatar_state

# ============================================================
# Minecraft 配置、整合包、命令和状态 API
# ============================================================
@app.get("/api/minecraft/config")
async def get_minecraft_config():
    config = load_config()
    mc = config.get("minecraft", {})
    return {
        "enabled": mc.get("enabled", False),
        "host": mc.get("host", "127.0.0.1"),
        "port": mc.get("port", 25565),
        "username": mc.get("username", "MyBot_AI"),
        "auth": mc.get("auth", "offline")
    }

@app.post("/api/minecraft/config")
async def update_minecraft_config(request: Request):
    data = await request.json()
    config = load_config() or {}
    mc = config.get("minecraft") or {}
    # 只更新表单里的这几项，保留 proactive / proactive_interval 等其它设置
    mc.update({
        "enabled": data.get("enabled", False),
        "host": data.get("host", "127.0.0.1"),
        "port": int(data.get("port", 25565)),
        "username": data.get("username", "MyBot_AI"),
        "auth": data.get("auth", "offline")
    })
    config["minecraft"] = mc
    save_config(config)
    # 推给已连接的桥接器：它会断开当前机器人并用新地址重新进服
    await mc_hub.push_config()
    return {"status": "ok", "bridge_connected": mc_hub.status()["bridge_connected"]}

PACK_DIR = Path("static/minecraft/packs")
PACK_DIR.mkdir(parents=True, exist_ok=True)

@app.post("/api/minecraft/packs")
async def upload_pack(file: UploadFile = File(...)):
    if not file.filename.endswith(".zip"):
        return JSONResponse(status_code=400, content={"error": "只支持 ZIP 格式"})
    safe_name = file.filename.replace(" ", "_")
    save_path = PACK_DIR / safe_name
    try:
        with open(save_path, "wb") as f:
            content = await file.read()
            f.write(content)
        if not zipfile.is_zipfile(save_path):
            save_path.unlink()
            return JSONResponse(status_code=400, content={"error": "无效的 ZIP 文件"})
        return {"status": "ok", "filename": safe_name}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@app.get("/api/minecraft/packs")
async def list_packs():
    packs = []
    for f in PACK_DIR.glob("*.zip"):
        packs.append({
            "name": f.name,
            "size": f.stat().st_size,
            "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat()
        })
    return packs

@app.delete("/api/minecraft/packs/{filename}")
async def delete_pack(filename: str):
    path = PACK_DIR / filename
    if not path.exists():
        return JSONResponse(status_code=404, content={"error": "文件不存在"})
    path.unlink()
    return {"status": "ok"}

@app.post("/api/minecraft/command")
async def send_minecraft_command(request: Request):
    """
    让机器人在服务器里执行一条指令，并返回真实结果：
    - 桥接器没连上 / 机器人不在服务器 / 超时 → success=false 和原因（HTTP 503/504）；
    - 成功 → success=true，output 是执行后 1~2 秒内服务器回给机器人的消息（例如“权限不足”“已传送”）。
    旧版用了 Starlette 不存在的 conn.send(str)，异常被吞掉后照样返回 ok。
    """
    try:
        data = await request.json()
    except Exception:
        data = {}
    command = str((data or {}).get("command", "")).strip().lstrip("/")
    if not command:
        return JSONResponse(status_code=400, content={"success": False, "error": "缺少 command 参数"})
    res = await mc_hub.request({"type": "send_command", "command": command}, timeout=10)
    output = (res.get("data") or {}).get("output", []) if isinstance(res.get("data"), dict) else []
    body = {"success": res["success"], "command": "/" + command, "output": output, "error": res.get("error", "")}
    if res["success"]:
        return body
    code = 504 if "没有回应" in body["error"] else 503
    return JSONResponse(status_code=code, content=body)


@app.get("/api/minecraft/bridge")
async def get_minecraft_bridge_status():
    """中转与桥接器状态：桥接器是否连接、机器人是否在服务器、最近错误"""
    return {**mc_hub.status(), "config": mc_hub.bridge_config()}

# ===== 新增：Minecraft 状态查询 =====
@app.get("/api/minecraft/status")
async def get_minecraft_status():
    """返回 AI 玩家的实时状态（如果适配器已加载）"""
    if not bot:
        return {"error": "Bot not initialized"}
    # 获取 Minecraft 适配器
    mc_adapter = None
    for adapter in bot.adapters:
        if adapter.platform_name == "minecraft_player":
            mc_adapter = adapter
            break
    if not mc_adapter:
        return {"error": "Minecraft 适配器未加载", "bridge": mc_hub.status()}
    # 组装状态：connected 表示“机器人真的在服务器里”，而不只是适配器连上了中转
    state = mc_adapter.ai_state.copy()
    state["nearby_players"] = mc_adapter.nearby_players
    hub = mc_hub.status()
    state["connected"] = hub["bot_online"]
    state["bridge"] = hub
    return state

# ============================================================
# 原有系统 API
# ============================================================
@app.get("/api/providers")
def get_providers():
    return PROVIDERS

@app.get("/api/config")
def get_config():
    return mask_secrets(load_config() or {})

@app.post("/api/config")
async def update_config(request: Request):
    data = await request.json()
    if not isinstance(data, dict):
        return JSONResponse(status_code=400, content={"error": "配置格式错误"})
    try:
        current = load_config() or {}
    except FileNotFoundError:
        current = {}
    save_config(merge_config(current, data))
    return {"status": "ok"}

@app.post("/api/config/reload")
async def reload_config():
    agent_plugin = bot.plugin_manager.get_plugin("agent_plugin")
    if agent_plugin:
        from plugins.agent_plugin import agent
        agent.reload()
        return {"status": "ok"}
    return {"error": "Agent not found"}

@app.get("/api/logs")
def get_logs():
    return log_messages[-100:]

@app.post("/api/logs/clear")
def clear_logs():
    log_messages.clear()
    return {"status": "ok"}

@app.get("/api/status")
def get_status():
    if bot is None:
        return {"error": "Bot not initialized"}
    main_tokens = sub_tokens = 0
    agent_plugin = bot.plugin_manager.get_plugin("agent_plugin")
    if agent_plugin:
        try:
            from plugins.agent_plugin import agent
            if agent:
                main_tokens, sub_tokens = agent.get_token_usage()
        except:
            pass
    return {
        "system": bot.get_system_info(),
        "adapters": bot.get_adapters_status(),
        "plugins": bot.get_plugins_info(),
        "stats": stats,
        "tokens": {"main_ai": main_tokens, "sub_ai": sub_tokens, "total": main_tokens + sub_tokens}
    }

@app.get("/api/stats")
def get_stats():
    return stats

@app.post("/api/chat")
async def chat_with_bot(request: Request):
    data = await request.json()
    msg = data.get("message", "")
    if not msg:
        return {"reply": "请输入内容~"}
    try:
        from plugins.agent_plugin import agent
        reply = await asyncio.wait_for(
            agent.process_message(msg, user_id="web_console", session_id="web_console"), timeout=30)
        return {"reply": reply}
    except asyncio.TimeoutError:
        return {"reply": "AI 思考太久了，请稍后再试~"}
    except Exception as e:
        return {"reply": f"出错了: {str(e)}"}

# ============================================================
# 插件管理 API
# ============================================================
@app.post("/api/plugins/upload")
async def upload_plugin(file: UploadFile = File(...)):
    if not file.filename.endswith(".zip"):
        return JSONResponse(status_code=400, content={"error": "只支持 ZIP 文件"})
    try:
        contents = await file.read()
        with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp:
            tmp.write(contents)
            tmp_path = tmp.name
        plugin_name = None
        with zipfile.ZipFile(tmp_path, "r") as zf:
            for member in zf.namelist():
                if member.startswith("/") or ".." in member:
                    raise ValueError("非法文件路径")
            extract_dir = tempfile.mkdtemp()
            zf.extractall(extract_dir)
            root_files = os.listdir(extract_dir)
            if len(root_files) == 1 and os.path.isdir(os.path.join(extract_dir, root_files[0])):
                source_path = os.path.join(extract_dir, root_files[0])
                plugin_dir = root_files[0]
            else:
                source_path = extract_dir
                plugin_dir = os.path.basename(extract_dir)
            py_files = [f for f in os.listdir(source_path) if f.endswith(".py")]
            if not py_files:
                return JSONResponse(status_code=400, content={"error": "ZIP 中没有 Python 文件"})
            plugin_name = plugin_dir if plugin_dir != os.path.basename(extract_dir) else py_files[0][:-3]
            plugins_dir = os.path.join(os.path.dirname(__file__), "..", "plugins")
            dest = os.path.join(plugins_dir, plugin_name)
            if os.path.exists(dest):
                return JSONResponse(status_code=400, content={"error": f"插件 '{plugin_name}' 已存在"})
            if os.path.isdir(source_path):
                shutil.move(source_path, dest)
            else:
                os.makedirs(dest, exist_ok=True)
                for item in os.listdir(source_path):
                    shutil.move(os.path.join(source_path, item), os.path.join(dest, item))
        os.unlink(tmp_path)
        shutil.rmtree(extract_dir, ignore_errors=True)
        if bot and plugin_name:
            try:
                mod = importlib.import_module(f"plugins.{plugin_name}")
                from core.plugin_manager import Plugin
                bot.plugin_manager.plugins[plugin_name] = Plugin(plugin_name, mod, bot.plugin_manager)
                return {"status": "ok", "plugin": plugin_name, "message": "插件已安装并激活"}
            except Exception as e:
                return {"status": "ok", "plugin": plugin_name, "message": f"插件已安装，激活失败: {e}"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@app.get("/api/plugins")
def get_plugins():
    return [{"name": n, "has_commands": bool(p.commands), "has_event_handler": p.has_event_handler,
             "has_schedule": p.schedule_task is not None, "config_schema": p.config_schema, "config": p.config}
            for n, p in bot.plugin_manager.plugins.items()]

@app.get("/api/plugins/{name}/config")
def get_plugin_config(name: str):
    p = bot.plugin_manager.get_plugin(name)
    if not p:
        return JSONResponse(status_code=404, content={"error": "plugin not found"})
    return {"name": name, "config": p.config, "schema": p.config_schema}

@app.post("/api/plugins/{name}/config")
async def save_plugin_config(name: str, request: Request):
    p = bot.plugin_manager.get_plugin(name)
    if not p:
        return JSONResponse(status_code=404, content={"error": "plugin not found"})
    p.save_config(await request.json())
    return {"status": "ok"}

@app.post("/api/plugins/scaffold")
async def scaffold_plugin(request: Request):
    data = await request.json()
    from core.scaffold import create_plugin
    return create_plugin(data.get("name", "my_plugin"), data.get("description", ""))

@app.get("/api/logs/file")
def get_log_file(lines: int = 200):
    try:
        log_path = Path("data/logs/bot.log")
        if not log_path.exists():
            return {"content": "暂无日志文件"}
        with open(log_path, "r", encoding="utf-8") as f:
            return {"content": "".join(f.readlines()[-lines:])}
    except:
        return {"content": "读取失败"}

@app.get("/api/performance")
def get_performance():
    try:
        import psutil
        return {
            "cpu": psutil.cpu_percent(interval=0.3),
            "memory": psutil.virtual_memory().percent,
            "disk": psutil.disk_usage("/").percent,
            "process_memory": round(psutil.Process().memory_info().rss / 1024 / 1024, 1)
        }
    except:
        return {"cpu": 0, "memory": 0, "disk": 0, "process_memory": 0}

@app.get("/api/plugins/export")
def export_plugins():
    if not bot:
        return []
    return [{"name": n, "commands": list(p.commands.keys()) if p.commands else [],
             "has_event_handler": p.has_event_handler, "has_schedule": p.schedule_task is not None,
             "config": p.config} for n, p in bot.plugin_manager.plugins.items()]

@app.post("/api/backup")
def create_backup():
    import shutil
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = Path("backups")
    backup_path.mkdir(exist_ok=True)
    shutil.make_archive(str(backup_path / f"backup_{timestamp}"), "zip", root_dir=".", base_dir=".")
    return {"status": "ok", "file": f"backup_{timestamp}.zip"}

# ============================================================
# 知识库 API
# ============================================================
@app.get("/api/knowledge")
def get_knowledge_list():
    kb_path = Path("data/knowledge")
    kb_path.mkdir(parents=True, exist_ok=True)
    docs = []
    for fname in os.listdir(str(kb_path)):
        if fname.endswith(".json"):
            with open(kb_path / fname, "r", encoding="utf-8") as f:
                doc = json.load(f)
                doc["file"] = fname
                docs.append(doc)
    return docs

@app.post("/api/knowledge")
async def add_knowledge(request: Request):
    data = await request.json()
    title = data.get("title", "").strip()
    content = data.get("content", "").strip()
    tags = data.get("tags", "")
    if not title or not content:
        return JSONResponse(status_code=400, content={"error": "标题和内容不能为空"})
    kb_path = Path("data/knowledge")
    kb_path.mkdir(parents=True, exist_ok=True)
    fname = title.replace("/", "_").replace("\\", "_") + ".json"
    doc = {"title": title, "content": content, "tags": [t.strip() for t in tags.split(",") if t.strip()]}
    with open(kb_path / fname, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    return {"status": "ok"}

@app.delete("/api/knowledge/{fname}")
def delete_knowledge(fname: str):
    kb_path = Path("data/knowledge") / fname
    if kb_path.exists():
        kb_path.unlink()
        return {"status": "ok"}
    return JSONResponse(status_code=404, content={"error": "文件不存在"})

# ============================================================
# 直播 API
# ============================================================
@app.post("/api/live/start")
async def api_start_live(request: Request):
    if not bot:
        return {"error": "Bot not initialized"}
    data = await request.json()
    topic = data.get("topic", "")
    with_stream = data.get("stream", False)
    agent_plugin = bot.plugin_manager.get_plugin("agent_plugin")
    if agent_plugin:
        from plugins.agent_plugin import agent
        msg = await agent.start_live(topic, with_stream=with_stream)
        return {"message": msg}
    return {"error": "Agent not found"}

@app.post("/api/live/stop")
async def api_stop_live():
    agent_plugin = bot.plugin_manager.get_plugin("agent_plugin")
    if agent_plugin:
        from plugins.agent_plugin import agent
        msg = await agent.end_live()
        return {"message": msg}
    return {"error": "Agent not found"}

@app.post("/api/live/switch_sis")
async def api_switch_sis():
    agent_plugin = bot.plugin_manager.get_plugin("agent_plugin")
    if agent_plugin:
        from plugins.agent_plugin import agent
        msg = await agent.live_switch_sis()
        return {"message": msg}
    return {"error": "Agent not found"}

@app.post("/api/live/switch_sister")
async def api_switch_sister():
    agent_plugin = bot.plugin_manager.get_plugin("agent_plugin")
    if agent_plugin:
        from plugins.agent_plugin import agent
        msg = await agent.live_switch_sister()
        return {"message": msg}
    return {"error": "Agent not found"}

@app.get("/api/live/status")
async def api_live_status():
    agent_plugin = bot.plugin_manager.get_plugin("agent_plugin")
    if agent_plugin:
        from plugins.agent_plugin import agent
        return agent.get_live_status()
    return {"status": "offline", "viewers": 0, "likes": 0, "history": []}

# ============================================================
# WebSocket TTS 端点
# ============================================================
@app.websocket("/ws/tts")
async def websocket_tts_endpoint(websocket: WebSocket):
    await websocket.accept()
    try:
        data = await websocket.receive_text()
        msg = json.loads(data)
        text = msg.get("text", "")
        if not text:
            await websocket.send_text(json.dumps({"error": "缺少文本"}))
            return
        from plugins.agent_plugin import agent
        await agent.start_tts_stream(text, websocket)
    except WebSocketDisconnect:
        print("TTS WebSocket 断开")
    except Exception as e:
        try:
            await websocket.send_text(json.dumps({"error": str(e)}))
        except:
            pass

# ============================================================
# VRM 活皮套
# ============================================================
@app.get("/vrm", response_class=HTMLResponse)
def vrm_display():
    config = load_config()
    vrm_config = config.get("vrm", {})
    if not vrm_config.get("enabled"):
        return HTMLResponse("<h1>VRM 未启用，请在配置文件或仪表盘中开启</h1>")
    model_path = vrm_config.get("model_path", "static/vrm/Chocolat.vrm")
    scale = vrm_config.get("scale", 1.0)
    x_offset = vrm_config.get("x_offset", 0)
    y_offset = vrm_config.get("y_offset", 0)
    transparent = vrm_config.get("background_transparent", True)

    bg_color = "transparent" if transparent else "#000"

    html = '''<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>VRM 活皮套 · VMC 实时驱动</title>

<style>
:root {
    --bg: #0d0d12; --bg-sidebar: #12121a; --bg-card: #1a1a24;
    --text: #ffffff; --text-dim: #a1a1aa; --text-muted: #71717a;
    --primary: #8b5cf6; --primary-hover: #7c3aed;
    --success: #10b981; --danger: #ef4444;
    --border: #27273a; --ring: rgba(139,92,246,0.3);
    --radius: 12px; --shadow: 0 4px 24px rgba(0,0,0,0.3);
}
* { margin:0; padding:0; box-sizing:border-box; }
body {
    background: var(--bg);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, "PingFang SC", "Microsoft YaHei", sans-serif;
    color: var(--text);
    display:flex;
    min-height:100vh;
}
.sidebar {
    width: 240px;
    background: var(--bg-sidebar);
    border-right: 1px solid var(--border);
    padding: 20px 12px;
    display:flex;
    flex-direction:column;
    gap: 4px;
}
.sidebar .logo {
    font-size: 1.1rem;
    font-weight: 600;
    color: var(--text);
    margin-bottom: 24px;
    padding: 0 12px;
    display:flex;
    align-items:center;
    gap: 10px;
}
.sidebar .logo span { font-size: 1.4rem; }
.nav-btn {
    width: 100%;
    text-align: left;
    padding: 10px 12px;
    border-radius: 8px;
    background: transparent;
    border: none;
    color: var(--text-dim);
    cursor: pointer;
    font-size: 0.9rem;
    transition: all 0.2s;
    display: flex;
    align-items: center;
    gap: 10px;
}
.nav-btn:hover { background: rgba(255,255,255,0.05); color: var(--text); }
.nav-btn.active { background: var(--primary); color: #fff; }
.nav-btn .icon { font-size: 1rem; width: 20px; text-align: center; }
.theme-toggle {
    margin-top: auto;
    padding: 10px;
    text-align: center;
    cursor: pointer;
    border-radius: 8px;
    background: rgba(255,255,255,0.03);
    color: var(--text-dim);
    font-size: 0.85rem;
    border: 1px solid var(--border);
}
.main { flex: 1; padding: 32px 40px; overflow-y: auto; background: var(--bg); }
.tab-content { display: none; }
.tab-content.active { display: block; }
h1 { font-size: 1.5rem; font-weight: 600; margin-bottom: 24px; color: var(--text); }
.card {
    background: var(--bg-card);
    border-radius: var(--radius);
    padding: 24px;
    margin-bottom: 20px;
    border: 1px solid var(--border);
}
.card h2 { font-size: 1rem; font-weight: 600; margin-bottom: 16px; color: var(--text); display: flex; align-items: center; gap: 8px; }
label { display: block; margin-bottom: 6px; color: var(--text-dim); font-size: 0.85rem; }
input, textarea, select {
    width: 100%;
    padding: 10px 12px;
    background: rgba(0,0,0,0.2);
    border: 1px solid var(--border);
    border-radius: 8px;
    color: var(--text);
    margin-bottom: 12px;
    outline: none;
    font-size: 0.9rem;
}
input:focus, textarea:focus, select:focus { border-color: var(--primary); box-shadow: 0 0 0 3px var(--ring); }
.btn {
    padding: 10px 20px;
    background: var(--primary);
    border: none;
    border-radius: 8px;
    color: #fff;
    font-size: 0.9rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
}
.btn:hover { background: var(--primary-hover); }
.btn.ghost { background: transparent; border: 1px solid var(--border); color: var(--text-dim); }
.btn.ghost:hover { border-color: var(--text-dim); color: var(--text); }
.btn.sm { padding: 6px 12px; font-size: 0.8rem; }
.status-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 12px; }
.status-item {
    background: rgba(255,255,255,0.02);
    border-radius: 10px;
    padding: 16px;
    text-align: center;
    border: 1px solid var(--border);
}
.status-item .value { font-size: 1.5rem; font-weight: 700; color: var(--primary); }
.status-item .label { font-size: 0.75rem; color: var(--text-muted); margin-top: 6px; }
.badge {
    display: inline-block;
    padding: 4px 10px;
    border-radius: 12px;
    font-size: 0.75rem;
    font-weight: 500;
    margin: 3px 5px;
    background: rgba(139,92,246,0.15);
    color: var(--primary);
}
.badge.on { background: rgba(16,185,129,0.15); color: var(--success); }
#log {
    background: rgba(0,0,0,0.3);
    border-radius: 10px;
    padding: 12px;
    height: 280px;
    overflow-y: auto;
    font-family: "Consolas", monospace;
    font-size: 0.8rem;
}
.log-line { padding: 4px 8px; border-radius: 6px; margin-bottom: 2px; }
.log-line.user { background: rgba(139,92,246,0.1); }
.log-line.bot { background: rgba(16,185,129,0.1); }
.plugin-card { background: rgba(255,255,255,0.02); border-radius: 10px; padding: 16px; margin-bottom: 10px; border: 1px solid var(--border); }
.plugin-card summary { cursor: pointer; font-weight: 600; font-size: 0.95rem; }
#chatBox { display: flex; flex-direction: column; gap: 8px; }
.chat-msg { max-width: 75%; padding: 10px 14px; border-radius: 14px; font-size: 0.9rem; }
.chat-msg.user { align-self: flex-end; background: var(--primary); color: #fff; }
.chat-msg.bot { align-self: flex-start; background: rgba(255,255,255,0.05); color: var(--text); }
@media (max-width: 768px) {
    body { flex-direction: column; }
    .sidebar { width: 100%; flex-direction: row; flex-wrap: wrap; padding: 10px; gap: 6px; }
    .sidebar .logo { margin-bottom: 0; margin-right: 12px; font-size: 1rem; }
    .nav-btn { padding: 8px 10px; font-size: 0.8rem; width: auto; }
    .main { padding: 16px; }
    .status-grid { grid-template-columns: repeat(2, 1fr); }
}
</style>

</head>
<body>
    <div id="status-tip">💤 待机中...</div>
    <div id="ws-status">│ 连接中...</div>
    <div id="debug">│ 初始化...</div>
    <script type="importmap">
    {
        "imports": {
            "three": "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js",
            "three/addons/": "https://cdn.jsdelivr.net/npm/three@0.160.0/examples/jsm/",
            "@pixiv/three-vrm": "https://cdn.jsdelivr.net/npm/@pixiv/three-vrm@2.1.2/lib/three-vrm.module.js"
        }
    }
    </script>
    <script type="module">
    import * as THREE from 'three';
    import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
    import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
    import { VRMLoaderPlugin } from '@pixiv/three-vrm';

    // ---- 场景 ----
    const scene = new THREE.Scene();
    scene.background = null;
    const camera = new THREE.PerspectiveCamera(45, window.innerWidth / window.innerHeight, 0.1, 100);
    camera.position.set(0, 1.2, 2.5);
    const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
    renderer.setSize(window.innerWidth, window.innerHeight);
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    renderer.setClearColor(0x000000, 0);
    document.body.appendChild(renderer.domElement);

    const light = new THREE.DirectionalLight(0xffffff, 1.5);
    light.position.set(1, 1, 1).normalize();
    scene.add(light);
    scene.add(new THREE.AmbientLight(0x555555));

    const controls = new OrbitControls(camera, renderer.domElement);
    controls.target.set(0, 1, 0);
    controls.update();
    controls.enableDamping = true;

    const mouse = new THREE.Vector2(0, 0);
    document.addEventListener('mousemove', (e) => {
        mouse.x = (e.clientX / window.innerWidth) * 2 - 1;
        mouse.y = -(e.clientY / window.innerHeight) * 2 + 1;
    });

    // ---- 加载 VRM ----
    const loader = new GLTFLoader();
    loader.register((parser) => new VRMLoaderPlugin(parser));
    const modelPath = '/''' + model_path + '''';
    let vrm = null;
    let clock = new THREE.Clock();
    const baseY = ''' + str(y_offset) + ''';
    const debugEl = document.getElementById('debug');
    const wsStatusEl = document.getElementById('ws-status');

    // ---- VMC 骨骼名称映射 ----
    const boneMap = {
        'Head': 'head',
        'Neck': 'neck',
        'UpperChest': 'upperChest',
        'Chest': 'chest',
        'Spine': 'spine',
        'Hips': 'hips',
        'LeftUpperArm': 'leftUpperArm',
        'LeftLowerArm': 'leftLowerArm',
        'LeftHand': 'leftHand',
        'RightUpperArm': 'rightUpperArm',
        'RightLowerArm': 'rightLowerArm',
        'RightHand': 'rightHand',
        'LeftUpperLeg': 'leftUpperLeg',
        'LeftLowerLeg': 'leftLowerLeg',
        'LeftFoot': 'leftFoot',
        'RightUpperLeg': 'rightUpperLeg',
        'RightLowerLeg': 'rightLowerLeg',
        'RightFoot': 'rightFoot',
        'LeftShoulder': 'leftShoulder',
        'RightShoulder': 'rightShoulder',
    };

    // ---- BlendShape 名称映射 ----
    const blendshapeMap = {
        'Blink': 'blink',
        'EyeOpen_L': 'eyeLid',
        'EyeOpen_R': 'eyeLid',
        'MouthOpen': 'aa',
        'MouthSmile': 'happy',
        'MouthFrown': 'sad',
        'Angry': 'angry',
        'Surprised': 'surprised',
    };

    // ---- 加载模型 ----
    loader.load(
        modelPath,
        (gltf) => {
            vrm = gltf.userData.vrm;
            vrm.scene.scale.set(''' + str(scale) + ''', ''' + str(scale) + ''', ''' + str(scale) + ''');
            vrm.scene.position.set(''' + str(x_offset) + ''', baseY, 0);
            vrm.scene.rotation.y = Math.PI;
            scene.add(vrm.scene);

            if (vrm.lookAt) vrm.lookAt.target = new THREE.Vector3(0, 0, 0);

            let presets = [], mapKeys = [];
            if (vrm.blendShapeProxy) {
                try { presets = vrm.blendShapeProxy.getPresetNames() || []; } catch(e) {}
                try { mapKeys = Object.keys(vrm.blendShapeProxy._blendShapeMap || {}); } catch(e) {}
            }
            debugEl.innerHTML = `▤ 预设: ${presets.join(', ') || '无'}\n▤ 映射: ${mapKeys.join(', ') || '无'}`;
            console.log('预设:', presets);
            console.log('映射:', mapKeys);

            // ---- 连接 WebSocket VMC 中继 ----
            const ws = new WebSocket('ws://' + window.location.host + '/ws/vmc');
            ws.onopen = () => {
                wsStatusEl.textContent = '● VMC 已连接';
                wsStatusEl.style.color = '#0f0';
            };
            ws.onclose = () => {
                wsStatusEl.textContent = '○ VMC 断开';
                wsStatusEl.style.color = '#f00';
            };
            ws.onerror = (e) => {
                wsStatusEl.textContent = '! WebSocket 错误';
                wsStatusEl.style.color = '#ff0';
            };
            ws.onmessage = (ev) => {
                try {
                    const data = JSON.parse(ev.data);
                    if (!vrm) return;
                    if (data.type === 'bone') {
                        const vrmName = boneMap[data.name];
                        if (vrmName && vrm.humanoid) {
                            const boneNode = vrm.humanoid.getBoneNode(vrmName);
                            if (boneNode) {
                                const pos = data.position;
                                boneNode.position.set(pos[0], pos[1], pos[2]);
                                const rot = data.rotation;
                                boneNode.quaternion.set(rot[0], rot[1], rot[2], rot[3]);
                            }
                        }
                    } else if (data.type === 'blendshape') {
                        if (vrm.blendShapeProxy) {
                            const vrmName = blendshapeMap[data.name] || data.name;
                            try {
                                vrm.blendShapeProxy.setValue(vrmName, data.weight);
                            } catch(e) {
                                console.warn('BlendShape 设置失败:', vrmName, e);
                            }
                        }
                    }
                } catch(e) {
                    console.warn('WebSocket 消息解析失败:', e);
                }
            };

            // ---- 动画循环（呼吸、眨眼、眼球追踪） ----
            let blinkTimer = 0;
            let breathPhase = 0;

            function animate() {
                requestAnimationFrame(animate);
                const delta = clock.getDelta();
                controls.update();

                if (!vrm) {
                    renderer.render(scene, camera);
                    return;
                }

                try {
                    // 呼吸
                    breathPhase += delta * 0.8;
                    vrm.scene.position.y = baseY + Math.sin(breathPhase) * 0.002;
                    vrm.scene.rotation.z = Math.sin(breathPhase * 0.7) * 0.002;

                    // 眨眼（备用）
                    blinkTimer += delta;
                    if (blinkTimer > 2.5 + Math.random() * 3) {
                        blinkTimer = 0;
                        if (vrm.blendShapeProxy) {
                            try {
                                vrm.blendShapeProxy.setValue('blink', 1.0);
                                setTimeout(() => {
                                    if (vrm && vrm.blendShapeProxy) vrm.blendShapeProxy.setValue('blink', 0);
                                }, 120);
                            } catch(e) {}
                        }
                    }

                    // 眼球追踪
                    if (vrm.lookAt) {
                        const lookTarget = new THREE.Vector3(mouse.x * 0.6, mouse.y * 0.3 + 0.2, 1.8);
                        vrm.lookAt.target.copy(lookTarget);
                    }
                } catch(e) {
                    console.error('动画循环出错:', e);
                }

                renderer.render(scene, camera);
            }
            animate();
        },
        undefined,
        (error) => {
            console.error('× VRM 加载失败:', error);
            document.getElementById('status-tip').textContent = '× 模型加载失败';
            document.getElementById('status-tip').style.opacity = '1';
            debugEl.innerHTML = `× 加载失败: ${error.message}`;
        }
    );

    window.addEventListener('resize', () => {
        camera.aspect = window.innerWidth / window.innerHeight;
        camera.updateProjectionMatrix();
        renderer.setSize(window.innerWidth, window.innerHeight);
    });
    </script>
</body>
</html>'''
    return HTMLResponse(html)

# ============================================================
# TTS 测试页面
# ============================================================
@app.get("/tts", response_class=HTMLResponse)
def tts_test_page():
    html = '''<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>TTS 语音合成测试</title>
    <style>
        body {
            background: #0a0a14;
            color: #d4d4e0;
            font-family: 'Segoe UI', sans-serif;
            display: flex;
            justify-content: center;
            align-items: center;
            min-height: 100vh;
            margin: 0;
        }
        .card {
            background: rgba(255,255,255,0.05);
            backdrop-filter: blur(12px);
            border-radius: 24px;
            padding: 40px;
            width: 90%;
            max-width: 600px;
            border: 1px solid rgba(255,255,255,0.08);
            box-shadow: 0 20px 60px rgba(0,0,0,0.6);
        }
        h1 {
            font-size: 1.8rem;
            font-weight: 300;
            margin-bottom: 8px;
            color: #a78bfa;
        }
        p.sub {
            color: #8a8aa0;
            margin-bottom: 28px;
        }
        textarea {
            width: 100%;
            padding: 14px;
            background: rgba(0,0,0,0.3);
            border: 1px solid #2a2a40;
            border-radius: 12px;
            color: #fff;
            font-size: 1rem;
            resize: vertical;
            min-height: 100px;
            outline: none;
            transition: border 0.2s;
        }
        textarea:focus {
            border-color: #a78bfa;
        }
        .btn {
            background: #7c3aed;
            border: none;
            color: #fff;
            font-weight: 600;
            padding: 12px 28px;
            border-radius: 40px;
            font-size: 1rem;
            cursor: pointer;
            transition: all 0.2s;
            margin-top: 16px;
            width: 100%;
        }
        .btn:hover {
            background: #6d28d9;
            transform: scale(1.02);
            box-shadow: 0 8px 24px rgba(124,58,237,0.3);
        }
        .btn:disabled {
            opacity: 0.5;
            cursor: not-allowed;
            transform: none;
            box-shadow: none;
        }
        #status {
            margin-top: 20px;
            font-size: 0.9rem;
            color: #8a8aa0;
            text-align: center;
        }
        #status .ok { color: #34d399; }
        #status .error { color: #f87171; }
        #audio-container {
            margin-top: 20px;
            display: none;
        }
        audio {
            width: 100%;
            border-radius: 12px;
        }
    </style>
</head>
<body>
<div class="card">
    <h1>▣ TTS 语音合成</h1>
    <p class="sub">输入文字，通过 WebSocket 实时合成语音</p>
    <textarea id="textInput" placeholder="输入你想让 AI 说的话...">你好，我是你的虚拟助手，很高兴见到你！</textarea>
    <button class="btn" id="speakBtn">🔊 合成并播放</button>
    <div id="status">│ 等待连接...</div>
    <div id="audio-container">
        <audio id="audioPlayer" controls></audio>
    </div>
</div>
<script>
    const textInput = document.getElementById('textInput');
    const speakBtn = document.getElementById('speakBtn');
    const statusEl = document.getElementById('status');
    const audioContainer = document.getElementById('audio-container');
    const audioPlayer = document.getElementById('audioPlayer');

    let ws = null;
    let isConnected = false;
    let audioChunks = [];

    function connectWebSocket() {
        if (ws && ws.readyState === WebSocket.OPEN) return;
        ws = new WebSocket('ws://' + window.location.host + '/ws/tts');
        ws.binaryType = 'arraybuffer';
        ws.onopen = () => {
            isConnected = true;
            statusEl.innerHTML = '● <span class="ok">WebSocket 已连接，可以合成</span>';
            speakBtn.disabled = false;
        };
        ws.onclose = () => {
            isConnected = false;
            statusEl.innerHTML = '× <span class="error">WebSocket 断开，尝试重连...</span>';
            speakBtn.disabled = true;
            setTimeout(connectWebSocket, 2000);
        };
        ws.onerror = (e) => {
            statusEl.innerHTML = '! <span class="error">WebSocket 错误</span>';
        };
        ws.onmessage = (ev) => {
            if (typeof ev.data === 'string') {
                try {
                    const msg = JSON.parse(ev.data);
                    if (msg.error) {
                        statusEl.innerHTML = '× ' + msg.error;
                        return;
                    }
                    if (msg.status === 'done') {
                        if (audioChunks.length > 0) {
                            const blob = new Blob(audioChunks, { type: 'audio/mpeg' });
                            const url = URL.createObjectURL(blob);
                            audioPlayer.src = url;
                            audioContainer.style.display = 'block';
                            audioPlayer.play();
                            statusEl.innerHTML = '● <span class="ok">播放中...</span>';
                            audioChunks = [];
                        }
                    }
                } catch(e) {
                    console.warn('非 JSON 消息', ev.data);
                }
            } else if (ev.data instanceof ArrayBuffer) {
                audioChunks.push(ev.data);
                statusEl.innerHTML = '│ 接收音频数据... (' + audioChunks.length + ' 块)';
            }
        };
    }

    function speak() {
        const text = textInput.value.trim();
        if (!text) {
            statusEl.innerHTML = '! 请输入文字';
            return;
        }
        if (!isConnected) {
            statusEl.innerHTML = '│ WebSocket 未连接，请稍候...';
            return;
        }
        audioChunks = [];
        audioContainer.style.display = 'none';
        statusEl.innerHTML = '│ 正在合成...';
        ws.send(JSON.stringify({ text: text }));
    }

    speakBtn.addEventListener('click', speak);
    textInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            speak();
        }
    });

    connectWebSocket();
</script>
</body>
</html>'''
    return HTMLResponse(html)

# ============================================================
# VMC 测试 API
# ============================================================
@app.post("/api/vmc/test")
async def test_vmc_connection(request: Request):
    data = await request.json()
    ip = data.get("ip", "127.0.0.1")
    port = data.get("port", 39539)
    try:
        # VMC 数据必须持续发送才能让 Warudo 保持住表情，这里持续 3 秒。
        from core.vmc_client import VMCClient
        client = VMCClient(ip=ip, port=port)
        client.set_expression("happy", 1.0)
        await asyncio.sleep(3)
        client.reset_all()
        client.close()
        return {"success": True, "message": f"已持续发送 3 秒开心表情到 {ip}:{port}，请观察 Warudo 皮套"}
    except Exception as e:
        return {"success": False, "message": str(e)}

@app.get("/vrm-viewer", response_class=HTMLResponse)
def vrm_viewer_page():
    try:
        with open("static/vrm_viewer.html", "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    except FileNotFoundError:
        return HTMLResponse("<h1>请创建 static/vrm_viewer.html</h1>")

# ============================================================
# 主仪表盘 HTML（专业版）
# ============================================================
HTML_CONTENT = r"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>MyBot · 智能控制台</title>
<style>
:root {
    --bg: #ffffff; --bg2: #f5f5f7; --card: rgba(255,255,255,0.8); --glass: rgba(0,0,0,0.03);
    --text: #1a1a2e; --text2: #4a4a68; --accent: #6366f1; --accent2: #4f46e5;
    --green: #059669; --red: #dc2626; --border: rgba(0,0,0,0.08);
    --shadow: 0 4px 20px rgba(0,0,0,0.08); --radius: 20px; --radius-sm: 12px;
    --bg-gradient: linear-gradient(135deg,#ffffff 0%,#f0f0f5 100%);
}
.dark-mode {
    --bg: #0a0a14; --bg2: #12122a; --card: rgba(255,255,255,0.03); --glass: rgba(255,255,255,0.05);
    --text: #e8e8f0; --text2: #94a3b8; --accent: #a78bfa; --accent2: #7c3aed;
    --green: #34d399; --red: #f87171; --border: rgba(255,255,255,0.08);
    --shadow: 0 8px 32px rgba(0,0,0,0.5);
    --bg-gradient: linear-gradient(135deg,#0a0a14 0%,#12122a 100%);
}
* { margin:0; padding:0; box-sizing:border-box; }
body { background:var(--bg-gradient); font-family:'Inter','Segoe UI','PingFang SC','Microsoft YaHei',sans-serif; color:var(--text); display:flex; min-height:100vh; transition:all 0.4s; overflow-x:hidden; }
.bg-blur { position:fixed; top:-20px; left:-20px; right:-20px; bottom:-20px; z-index:-1; filter:blur(80px); transition:background 0.5s; background:radial-gradient(ellipse at 50% 50%, rgba(139,92,246,0.12) 0%, transparent 60%), radial-gradient(ellipse at 80% 20%, rgba(59,130,246,0.08) 0%, transparent 50%), radial-gradient(ellipse at 20% 80%, rgba(236,72,153,0.08) 0%, transparent 50%); }
.sidebar { width:280px; background:rgba(26,26,46,0.8); backdrop-filter:blur(20px); padding:32px 20px; border-right:1px solid var(--border); display:flex; flex-direction:column; gap:6px; box-shadow:var(--shadow); z-index:10; }
.sidebar .logo { font-size:1.4rem; font-weight:700; color:var(--accent); margin-bottom:28px; padding:0 14px; display:flex; align-items:center; gap:10px; letter-spacing:0.5px; }
.sidebar .logo span { font-size:1.8rem; }
.nav-btn { width:100%; text-align:left; padding:13px 18px; border-radius:var(--radius-sm); background:transparent; border:none; color:var(--text2); cursor:pointer; font-size:0.95rem; transition:all 0.25s; display:flex; align-items:center; gap:12px; font-weight:500; }
.nav-btn:hover { background:var(--glass); color:var(--text); transform:translateX(4px); }
.nav-btn.active { background:linear-gradient(135deg,var(--accent),var(--accent2)); color:#fff; font-weight:600; box-shadow:0 4px 20px rgba(139,92,246,0.4); }
.nav-btn .icon { font-size:1.2rem; width:24px; text-align:center; }
.theme-toggle { margin-top:auto; padding:12px; text-align:center; cursor:pointer; border-radius:var(--radius-sm); background:var(--glass); color:var(--text2); transition:all 0.3s; font-size:0.9rem; font-weight:500; border:1px solid var(--border); }
.theme-toggle:hover { background:var(--accent2); color:#fff; border-color:var(--accent); }
.main { flex:1; padding:40px 48px; overflow-y:auto; }
.tab-content { display:none; animation:fadeIn 0.35s ease; }
.tab-content.active { display:block; }
@keyframes fadeIn { from{opacity:0;transform:translateY(12px);} to{opacity:1;transform:translateY(0);} }
h1 { font-size:2rem; font-weight:700; margin-bottom:28px; color:var(--text); letter-spacing:-0.5px; }
.card { background:var(--card); backdrop-filter:blur(20px); border-radius:var(--radius); padding:28px 32px; margin-bottom:24px; border:1px solid var(--border); box-shadow:var(--shadow); transition:all 0.3s; }
.card:hover { border-color:rgba(139,92,246,0.3); transform:translateY(-2px); box-shadow:0 12px 48px rgba(0,0,0,0.5); }
.card h2 { font-size:1.1rem; font-weight:600; margin-bottom:20px; color:var(--text); display:flex; align-items:center; gap:10px; }
label { display:block; margin-bottom:6px; color:var(--text2); font-size:0.85rem; font-weight:500; }
input,textarea,select { width:100%; padding:12px 16px; background:var(--glass); border:1px solid var(--border); border-radius:var(--radius-sm); color:var(--text); margin-bottom:16px; outline:none; font-size:0.92rem; transition:all 0.2s; }
input:focus,textarea:focus,select:focus { border-color:var(--accent); box-shadow:0 0 0 3px rgba(139,92,246,0.15); }
textarea { resize:vertical; min-height:80px; font-family:inherit; }
.btn { padding:12px 26px; background:linear-gradient(135deg,var(--accent),var(--accent2)); border:none; border-radius:var(--radius-sm); color:#fff; font-size:0.92rem; font-weight:600; cursor:pointer; transition:all 0.3s; display:inline-flex; align-items:center; gap:8px; box-shadow:0 4px 16px rgba(139,92,246,0.3); }
.btn:hover { transform:translateY(-3px); box-shadow:0 8px 28px rgba(139,92,246,0.5); }
.btn.ghost { background:var(--glass); color:var(--text); box-shadow:none; border:1px solid var(--border); }
.btn.ghost:hover { background:rgba(139,92,246,0.15); border-color:var(--accent); }
.btn.sm { padding:8px 16px; font-size:0.85rem; }
.status-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:16px; }
.status-item { background:var(--glass); border-radius:var(--radius-sm); padding:22px 18px; text-align:center; border:1px solid var(--border); transition:all 0.3s; }
.status-item:hover { border-color:var(--accent); transform:translateY(-3px); box-shadow:0 8px 24px rgba(139,92,246,0.2); }
.status-item .value { font-size:1.9rem; font-weight:700; color:var(--accent); }
.status-item .label { font-size:0.8rem; color:var(--text2); margin-top:8px; font-weight:500; }
.badge { display:inline-block; padding:6px 14px; border-radius:24px; font-size:0.8rem; font-weight:500; margin:4px 6px; background:rgba(139,92,246,0.15); color:var(--accent); border:1px solid rgba(139,92,246,0.3); transition:all 0.2s; }
.badge.on { background:rgba(52,211,153,0.15); color:var(--green); border-color:rgba(52,211,153,0.4); }
#log { background:rgba(0,0,0,0.2); border-radius:var(--radius-sm); padding:16px; height:300px; overflow-y:auto; font-family:'Consolas','Monaco',monospace; font-size:0.85rem; line-height:1.7; border:1px solid var(--border); }
.log-line { padding:5px 10px; border-radius:8px; margin-bottom:4px; }
.log-line.user { background:rgba(139,92,246,0.15); border-left:3px solid var(--accent); }
.log-line.bot { background:rgba(52,211,153,0.1); border-left:3px solid var(--green); }
.plugin-card { background:var(--glass); border-radius:var(--radius-sm); padding:18px 22px; margin-bottom:12px; border:1px solid var(--border); transition:all 0.25s; }
.plugin-card:hover { border-color:var(--accent); transform:translateX(4px); }
.plugin-card summary { cursor:pointer; font-weight:600; font-size:0.98rem; color:var(--text); }
.bar-chart { display:flex; align-items:flex-end; gap:12px; height:160px; padding:12px 0; }
.bar { flex:1; background:linear-gradient(180deg,var(--accent),var(--accent2)); border-radius:8px 8px 0 0; min-height:6px; position:relative; transition:all 0.4s; }
.bar:hover { opacity:0.85; transform:scaleX(1.05); }
.bar .val { position:absolute; top:-24px; left:50%; transform:translateX(-50%); font-size:0.72rem; font-weight:600; color:var(--text); }
.bar .lbl { position:absolute; bottom:-24px; left:50%; transform:translateX(-50%); font-size:0.72rem; color:var(--text2); font-weight:500; }
#chatBox { display:flex; flex-direction:column; gap:6px; padding:8px; }
.chat-msg { max-width:72%; padding:10px 16px; border-radius:18px; word-break:break-word; font-size:0.92rem; line-height:1.5; }
.chat-msg.user { align-self:flex-end; background:linear-gradient(135deg,var(--accent),var(--accent2)); color:#fff; box-shadow:0 4px 12px rgba(139,92,246,0.3); }
.chat-msg.bot { align-self:flex-start; background:var(--glass); color:var(--text); border:1px solid var(--border); }
.game-pack-item { display:flex; justify-content:space-between; align-items:center; padding:10px 14px; border-bottom:1px solid var(--border); transition:all 0.2s; }
.game-pack-item:hover { background:var(--glass); }
.game-pack-item button { margin-left:14px; }
@media (max-width:768px) {
    body { flex-direction:column; }
    .sidebar { width:100%; flex-direction:row; flex-wrap:wrap; padding:14px; gap:8px; }
    .sidebar .logo { margin-bottom:0; margin-right:14px; font-size:1.1rem; }
    .nav-btn { padding:9px 14px; font-size:0.82rem; width:auto; }
    .main { padding:18px; }
    .status-grid { grid-template-columns:repeat(2,1fr); }
}
</style>
</head>
<body>
<div class="bg-blur" id="bgBlur"></div>
<div class="sidebar">
    <div class="logo"><span>▣</span> MyBot 控制台</div>
    <button class="nav-btn active" data-tab="dashboard" onclick="switchTab('dashboard',this)"><span class="icon">▤</span> 仪表盘</button>
    <button class="nav-btn" data-tab="chat" onclick="switchTab('chat',this)"><span class="icon">▫</span> 对话</button>
    <button class="nav-btn" data-tab="stats" onclick="switchTab('stats',this)"><span class="icon">▁</span> 统计</button>
    <button class="nav-btn" data-tab="config" onclick="switchTab('config',this)"><span class="icon">⚙</span> 配置</button>
    <button class="nav-btn" data-tab="plugins" onclick="switchTab('plugins',this)"><span class="icon">▫</span> 插件</button>
    <button class="nav-btn" data-tab="knowledge" onclick="switchTab('knowledge',this)"><span class="icon">▤</span> 知识库</button>
    <button class="nav-btn" data-tab="live" onclick="switchTab('live',this)"><span class="icon">◉</span> 直播</button>
    <button class="nav-btn" data-tab="game" onclick="switchTab('game',this)"><span class="icon">▢</span> 游戏</button>
    <button class="nav-btn" data-tab="logs" onclick="switchTab('logs',this)"><span class="icon">▤</span> 日志</button>
    <div class="theme-toggle" onclick="toggleTheme()">◐ 切换主题</div>
</div>
<div class="main">
    <!-- 仪表盘 -->
    <div id="tab-dashboard" class="tab-content active">
        <h1>控制台</h1>
        <div class="card"><h2><span class="icon">▤</span> 系统状态</h2><div class="status-grid" id="statusGrid"></div></div>
        <div class="card"><h2><span class="icon">⚙</span> 适配器</h2><div id="adapterList">加载中...</div></div>
        <div class="card"><h2><span class="icon">▫</span> 已加载插件</h2><div id="pluginList">加载中...</div></div>
    </div>

    <!-- 聊天 -->
    <div id="tab-chat" class="tab-content">
        <h1><span class="icon">▫</span> 与 AI 对话</h1>
        <div class="card" style="height:65vh;display:flex;flex-direction:column;">
            <div id="chatBox" style="flex:1;overflow-y:auto;padding:10px;background:var(--glass);border-radius:12px;margin-bottom:12px;"></div>
            <div style="display:flex;gap:10px;">
                <input id="chatInput" type="text" placeholder="输入消息..." style="flex:1;margin-bottom:0;" onkeydown="if(event.key==='Enter')sendChat()">
                <button class="btn" onclick="sendChat()">发送</button>
            </div>
        </div>
    </div>

    <!-- 统计 -->
    <div id="tab-stats" class="tab-content">
        <h1>▁ 数据统计</h1>
        <div class="card"><h2>▤ 总览</h2><div class="status-grid" id="statsGrid"></div></div>
        <div class="card"><h2>│ 每日消息量（近7天）</h2><div class="bar-chart" id="dailyChart"></div></div>
    </div>

    <!-- 配置 -->
    <div id="tab-config" class="tab-content">
        <h1>⚙ 系统配置</h1>
        <div class="card">
            <h2>▣ 大模型提供商</h2>
            <label>提供商</label>
            <select id="llm_provider" onchange="onProviderChange()">
                <option value="deepseek">DeepSeek</option>
                <option value="openai">OpenAI</option>
                <option value="qwen">通义千问</option>
                <option value="custom">自定义</option>
            </select>
            <div id="customApiBase" style="display:none;"><label>API Base URL</label><input id="llm_custom_api_base" type="text" placeholder="https://api.deepseek.com/v1"></div>
            <label>API Key</label><input id="llm_api_key" type="password" placeholder="sk-...">
            <div style="display:flex;gap:14px;">
                <div style="flex:1"><label>主模型</label><input id="llm_main_model" list="mainModelList"><datalist id="mainModelList"></datalist></div>
                <div style="flex:1"><label>子模型</label><input id="llm_sub_model" list="subModelList"><datalist id="subModelList"></datalist></div>
            </div>
            <div style="display:flex;gap:14px;">
                <div style="flex:1"><label>主AI人设</label><textarea id="main_persona" rows="3"></textarea></div>
                <div style="flex:1"><label>子AI人设</label><textarea id="sub_persona" rows="3"></textarea></div>
            </div>
        </div>
        <div class="card">
            <h2>⊗ 嵌入模型（Embedding）</h2>
            <label>API Base URL</label><input id="emb_api_base" type="text" placeholder="https://api.deepseek.com/v1">
            <label>API Key</label><input id="emb_api_key" type="password">
            <label>模型名</label><input id="emb_model" placeholder="deepseek-chat">
        </div>
        <div class="card">
            <h2>▁ 重排序模型（Rerank）</h2>
            <label>API Base URL</label><input id="rerank_api_base" type="text" placeholder="可选">
            <label>API Key</label><input id="rerank_api_key" type="password">
            <label>模型名</label><input id="rerank_model" placeholder="可选">
            <label>本地服务地址</label><input id="rerank_local_url" type="text" placeholder="http://localhost:8888/rerank">
        </div>
        <div class="card">
            <h2>◐ 行为设置</h2>
            <label><input type="checkbox" id="proactive"> 主动发言</label>
            <label><input type="checkbox" id="group_at_only"> 群聊仅@回复</label>
        </div>
        <div class="card">
            <h2>▢ 多模态配置</h2>
            <label><input type="checkbox" id="multimodal_enabled"> 启用多模态</label>
            <label>提供商</label><select id="mm_provider"><option value="">--</option></select>
            <label>API Key</label><input id="mm_api_key" type="password">
            <label>模型</label><input id="mm_model" placeholder="vision-model">
        </div>
        <div class="card">
            <h2>▣ 语音合成（TTS）</h2>
            <label><input type="checkbox" id="tts_enabled"> 启用TTS</label>
            <label>提供商</label>
            <select id="tts_provider" onchange="toggleTtsProvider()">
                <option value="fish">Fish Audio</option>
                <option value="edge">Edge TTS</option>
                <option value="vits">VITS</option>
                <option value="openai">OpenAI TTS</option>
            </select>
            <div id="ttsFishConfig"><label>Fish API Key</label><input id="tts_fish_api_key" type="password"><label>Fish 音色</label><input id="tts_fish_voice" type="text" placeholder="default"></div>
            <div id="ttsEdgeConfig" style="display:none;"><label>语音角色</label><input id="tts_edge_voice" type="text" placeholder="zh-CN-XiaoxiaoNeural"></div>
            <div id="ttsOpenaiConfig" style="display:none;"><label>模型</label><input id="tts_openai_model" type="text" placeholder="tts-1"><label>音色</label><input id="tts_openai_voice" type="text" placeholder="alloy"></div>
            <div id="ttsVitsConfig" style="display:none;"><label>API地址</label><input id="tts_vits_api" type="text" placeholder="http://localhost:5000/api/tts"></div>
            <label>语速</label><input id="tts_speed" type="number" step="0.1" value="1.0">
        </div>
        <div class="card">
            <h2>◈ 内容审核</h2>
            <label><input type="checkbox" id="cf_enabled"> 启用审核</label>
            <label>审核模式</label>
            <select id="cf_mode" onchange="toggleCfMode()">
                <option value="keyword">关键词</option>
                <option value="ai">AI审核</option>
                <option value="both">两者</option>
            </select>
            <label>屏蔽词（逗号分隔）</label><input id="cf_block_words" type="text" placeholder="敏感词1,敏感词2">
            <div id="cfAiConfig"><label>AI审核 API Base</label><input id="cf_ai_base" type="text" placeholder="https://api.openai.com/v1"><label>API Key</label><input id="cf_ai_key" type="password"><label>模型</label><input id="cf_ai_model" type="text" value="omni-moderation-latest"></div>
        </div>
        <div class="card">
            <h2>▣ 语音识别（STT）</h2>
            <label><input type="checkbox" id="stt_enabled"> 启用STT</label>
            <label>API Base URL</label><input id="stt_api_base" type="text" placeholder="https://api.openai.com/v1">
            <label>API Key</label><input id="stt_api_key" type="password">
            <label>模型</label><input id="stt_model" type="text" value="whisper-1">
        </div>
        <div class="card">
            <h2>◐ Live2D 皮套</h2>
            <label><input type="checkbox" id="live2d_enabled"> 启用 Live2D</label>
            <label>模型名称</label><input id="live2d_model_name" type="text" placeholder="my_model">
            <label>模型文件夹路径</label><input id="live2d_model_path" type="text" placeholder="static/live2d/my_model/">
            <label>缩放</label><input id="live2d_scale" type="number" step="0.1" value="1.0">
            <label>×偏移</label><input id="live2d_x_offset" type="number" value="0">
            <label>Y偏移</label><input id="live2d_y_offset" type="number" value="0">
        </div>
        <div class="card">
            <h2>◐ VRM 3D皮套</h2>
            <label><input type="checkbox" id="vrm_enabled"> 启用 VRM</label>
            <label>模型路径</label><input id="vrm_model_path" type="text" placeholder="static/vrm/model.vrm">
            <label>缩放</label><input id="vrm_scale" type="number" step="0.1" value="1.0">
            <label>×偏移</label><input id="vrm_x_offset" type="number" value="0">
            <label>Y偏移</label><input id="vrm_y_offset" type="number" value="0">
        </div>
        <div class="card">
            <h2>●● 权限管理</h2>
            <label>管理员ID（逗号分隔）</label><input id="admin_users" placeholder="admin,12345">
            <label>黑名单ID</label><input id="blacklist_users" placeholder="">
            <button class="btn sm ghost" onclick="reloadConfig()">🔄 重载配置</button>
        </div>
        <div class="card">
            <h2>◦ 插件市场（预留）</h2>
            <label><input type="checkbox" id="plugin_market_enabled"> 启用插件市场</label>
            <label>仓库地址</label><input id="plugin_market_url" placeholder="https://plugins.mybot.com">
        </div>
        <div class="card">
            <h2>◉ 直播配置</h2>
            <label><input type="checkbox" id="live_enabled" onchange="toggleLiveConfig()"> 启用直播功能</label>
            <div id="liveConfigPanel" style="display:none;">
                <label>默认直播话题</label><input id="live_topic" type="text" placeholder="今天和大家随便聊聊~">
                <label>妹妹名字</label><input id="sister_name" type="text" placeholder="小莓">
                <label>妹妹人设</label><textarea id="sister_persona" rows="2" placeholder="活泼可爱，说话带~和♪"></textarea>
                <label>弹幕保留条数</label><input id="danmaku_retention" type="number" value="5">
                <label>对话上下文轮数</label><input id="context_rounds" type="number" value="6">
                <label>回复最大字数</label><input id="reply_max_length" type="number" value="50">
                <hr style="margin:16px 0; border-color:var(--border);">
                <h3 style="font-size:0.95rem; margin-bottom:12px;">B站直播权限</h3>
                <label>B站管理员ID（逗号分隔）</label><input id="bili_admin_users" placeholder="123456,789012">
                <label>B站黑名单ID（逗号分隔）</label><input id="bili_blacklist_users" placeholder="345678,901234">
            </div>
        </div>
        <div class="card">
            <h2>◉ VMC 协议配置</h2>
            <label><input type="checkbox" id="vmc_enabled" onchange="toggleVmcConfig()"> 启用 VMC 控制</label>
            <div id="vmcConfigPanel">
                <label>VMC 服务 IP</label><input id="vmc_ip" type="text" placeholder="127.0.0.1">
                <label>VMC 服务端口</label><input id="vmc_port" type="number" placeholder="39539">
                <button class="btn sm ghost" onclick="testVmcConnection()">🧪 测试连接</button>
                <span id="vmc_test_result" style="margin-left:12px;font-size:0.85rem;"></span>
            </div>
        </div>
        <div class="card">
            <h2>⊕ 适配器</h2>
            <label>OneBot WebSocket 地址</label><input id="onebot_ws_url" type="text" placeholder="ws://127.0.0.1:3001">
            <label>Telegram Bot Token（预留）</label><input id="tg_token" placeholder="">
        </div>
        <button class="btn" onclick="saveAgentConfig()" style="margin-top:10px;">▫ 保存全部配置</button>
    </div>

    <!-- 插件 -->
    <div id="tab-plugins" class="tab-content">
        <h1>▫ 插件管理</h1>
        <div class="card"><h2>□ 安装插件</h2><input type="file" id="pluginZip" accept=".zip"><button class="btn" onclick="uploadPlugin()">⬆️ 上传安装</button><p id="uploadMsg" style="margin-top:10px;"></p></div>
        <div class="card"><h2>⚙ 快速创建插件</h2><input id="newPluginName" type="text" placeholder="插件名称"><button class="btn" onclick="createPlugin()">生成模板</button></div>
        <div id="pluginCards"></div>
    </div>

    <!-- 知识库 -->
    <div id="tab-knowledge" class="tab-content">
        <h1>▤ 知识库管理</h1>
        <div class="card"><h2>➕ 添加知识</h2><label>标题</label><input id="kbTitle" type="text" placeholder="知识标题"><label>内容</label><textarea id="kbContent" rows="4" placeholder="知识内容"></textarea><label>标签</label><input id="kbTags" type="text" placeholder="帮助,使用说明"><button class="btn" onclick="addKnowledge()">添加</button></div>
        <div class="card"><h2>▤ 已有知识</h2><div id="knowledgeList"></div></div>
    </div>

    <!-- 直播 -->
    <div id="tab-live" class="tab-content">
        <h1>◉ 直播管理</h1>
        <div class="card">
            <h2>⚙ B站直播配置</h2>
            <label>直播间房间号</label><input id="bili_room_id" type="text" placeholder="输入你的直播间号">
            <label>Cookie（F12→控制台→document.cookie）</label><input id="bili_cookie" type="password" placeholder="粘贴完整cookie">
            <label>B站UID</label><input id="bili_uid" type="text" placeholder="你的B站UID">
            <label>B站管理员ID（逗号分隔）</label><input id="bili_admin_users" type="text" placeholder="管理员ID">
            <label>B站黑名单ID（逗号分隔）</label><input id="bili_blacklist_users" type="text" placeholder="黑名单ID">
            <button class="btn" onclick="saveBiliConfig()">▫ 保存B站配置</button>
        </div>
        <div class="card">
            <h2>◉ 推流配置</h2>
            <label>RTMP 推流地址</label><input id="live_rtmp_url" type="text" placeholder="rtmp://live-push.bilivideo.com/live-bvc/">
            <label>推流密钥</label><input id="live_rtmp_key" type="password" placeholder="从B站直播设置中获取">
            <label>FFmpeg 路径</label><input id="live_ffmpeg_path" type="text" placeholder="ffmpeg">
            <button class="btn sm" onclick="saveLiveStreamConfig()">▫ 保存推流配置</button>
        </div>
        <div class="card">
            <h2>◉ 直播控制</h2>
            <p>状态：<span id="liveStatusText2">离线</span></p>
            <p>观众：<span id="liveViewers2">0</span> | 点赞：<span id="liveLikes2">0</span></p>
            <label><input type="checkbox" id="live_with_stream"> 启用视频推流</label>
            <button class="btn" onclick="startLiveFromPage()">► 一键开播</button>
            <button class="btn ghost" onclick="endLiveFromPage()">□ 下播</button>
            <button class="btn sm ghost" onclick="switchSisFromPage()">● 换妹妹</button>
            <button class="btn sm ghost" onclick="switchSisterFromPage()">◆ 换姐姐</button>
        </div>
        <div class="card">
            <h2>▫ 弹幕互动记录</h2>
            <div id="liveDanmakuLog" style="max-height:300px;overflow-y:auto;font-family:monospace;font-size:0.82rem;background:var(--glass);padding:10px;border-radius:8px;"></div>
        </div>
    </div>

    <!-- 游戏（Minecraft） -->
    <div id="tab-game" class="tab-content">
        <h1>▢ 游戏管理 · Minecraft</h1>
        <div class="card">
            <h2>⚙ 服务器连接配置</h2>
            <label><input type="checkbox" id="mc_enabled" onchange="toggleMcConfig()"> 启用 Minecraft 适配器</label>
            <div id="mcConfigPanel">
                <label>服务器地址</label><input id="mc_host" type="text" placeholder="127.0.0.1">
                <label>端口</label><input id="mc_port" type="number" placeholder="25565">
                <label>AI 玩家名</label><input id="mc_username" type="text" placeholder="MyBot_AI">
                <label>登录模式</label>
                <select id="mc_auth">
                    <option value="offline">离线模式 (Offline)</option>
                    <option value="microsoft">正版 (Microsoft)</option>
                </select>
                <button class="btn" onclick="saveMinecraftConfig()">▫ 保存配置</button>
                <span id="mcConfigStatus" style="margin-left:12px;"></span>
            </div>
        </div>
        <!-- ===== 新增：实时状态显示 ===== -->
        <div class="card">
            <h2>● AI 实时状态</h2>
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;">
                <div><span style="color:var(--text2);">坐标</span><br><span id="mc_coord">未知</span></div>
                <div><span style="color:var(--text2);">血量</span><br><span id="mc_health">-</span> / 20</div>
                <div><span style="color:var(--text2);">饥饿</span><br><span id="mc_food">-</span> / 20</div>
                <div><span style="color:var(--text2);">模式</span><br><span id="mc_gamemode">-</span></div>
                <div><span style="color:var(--text2);">周围玩家</span><br><span id="mc_players">-</span></div>
                <div><span style="color:var(--text2);">连接状态</span><br><span id="mc_connected">×</span></div>
            </div>
        </div>
        <div class="card">
            <h2>□ 整合包管理</h2>
            <p>上传 ZIP 格式的整合包，供玩家下载或后续用于启动器。</p>
            <input type="file" id="packUpload" accept=".zip">
            <button class="btn" onclick="uploadPack()">⬆️ 上传整合包</button>
            <div id="packList" style="margin-top:16px;"></div>
        </div>
        <div class="card">
            <h2>⊗ 桥接状态</h2>
            <p>桥接器：<span id="mcBridgeCount">-</span></p>
            <p>机器人：<span id="mcBotState">-</span></p>
            <button class="btn sm ghost" onclick="refreshMcBridgeStatus()">🔄 刷新</button>
            <div style="margin-top:12px;display:flex;gap:8px;">
                <input id="mcCommand" type="text" placeholder="服务器指令，例如 time set day（不用加 /）" style="flex:1">
                <button class="btn sm" onclick="sendMcCommand()">执行</button>
            </div>
            <pre id="mcCommandResult" style="white-space:pre-wrap;margin-top:8px;"></pre>
        </div>
    </div>

    <!-- 日志 -->
    <div id="tab-logs" class="tab-content">
        <h1>▤ 对话日志</h1>
        <div class="card"><div id="log"></div><button class="btn ghost sm" onclick="clearLogs()" style="margin-top:10px;">× 清空日志</button></div>
    </div>
</div>

<script>
// ===== 全局变量 =====
var currentTab='dashboard', theme='light';
var providers={}, allModels={};

// ===== 主题 =====
function toggleTheme(){
    theme=theme==='dark'?'light':'dark';
    document.body.classList.toggle('dark-mode',theme==='dark');
    localStorage.setItem('mybot_theme',theme);
    // 强制重绘，确保过渡生效
    document.body.style.opacity='0.99';
    setTimeout(function(){ document.body.style.opacity='1'; }, 50);
}

// ===== 切换标签 =====
function switchTab(tab,btn){
    document.querySelectorAll('.tab-content').forEach(e=>e.classList.remove('active'));
    document.getElementById('tab-'+tab).classList.add('active');
    document.querySelectorAll('.nav-btn').forEach(b=>b.classList.remove('active'));
    if(btn)btn.classList.add('active');
    currentTab=tab;
    if(tab==='plugins') loadPluginCards();
    if(tab==='stats') loadStats();
    if(tab==='knowledge') loadKnowledge();
    if(tab==='live') { loadBiliConfig(); updateLiveStatus2(); }
    if(tab==='game') { loadMinecraftConfig(); loadPackList(); updateMcBridgeStatus(); updateMcStatus(); }
}

// ===== 加载提供商 =====
async function loadProviders(){
    var r=await fetch('/api/providers');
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
    var p=document.getElementById('tts_provider').value;
    document.getElementById('ttsFishConfig').style.display=p==='fish'?'block':'none';
    document.getElementById('ttsEdgeConfig').style.display=p==='edge'?'block':'none';
    document.getElementById('ttsOpenaiConfig').style.display=p==='openai'?'block':'none';
    document.getElementById('ttsVitsConfig').style.display=p==='vits'?'block':'none';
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
async function loadStatus(){
    var r=await fetch('/api/status'); var d=await r.json();
    var s=d.system, a=d.adapters, p=d.plugins, t=d.tokens;
    document.getElementById('statusGrid').innerHTML=
        '<div class="status-item"><div class="value">'+(s.running?'●':'○')+'</div><div class="label">运行状态</div></div>'+
        '<div class="status-item"><div class="value">'+s.uptime_seconds+'s</div><div class="label">运行时长</div></div>'+
        '<div class="status-item"><div class="value">'+(t?t.total:0)+'</div><div class="label">Token 消耗</div></div>'+
        '<div class="status-item"><div class="value">'+s.python_version+'</div><div class="label">Python</div></div>';
    var ah=''; a.forEach(function(x){ ah+='<span class="badge'+(x.running?' on':'')+'">'+x.name+' '+(x.running?'●':'×')+'</span>'; });
    document.getElementById('adapterList').innerHTML=ah;
    var ph=''; p.forEach(function(x){ ph+='<span class="badge">'+x.name+' '+(x.has_event_handler?'▣':'▣')+'</span>'; });
    document.getElementById('pluginList').innerHTML=ph;
}

// ===== 统计 =====
async function loadStats(){
    var r=await fetch('/api/stats'); var d=await r.json();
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
    var r=await fetch('/api/logs'); var logs=await r.json();
    document.getElementById('log').innerHTML=logs.map(function(l){return '<div class="log-line '+l.role+'"><span style="color:var(--accent)">['+l.role+']</span> '+l.content+'</div>'}).join('');
}
async function clearLogs(){ await fetch('/api/logs/clear',{method:'POST'}); document.getElementById('log').innerHTML=''; }

// ===== 聊天 =====
async function sendChat(){
    var input=document.getElementById('chatInput'), msg=input.value.trim(); if(!msg) return;
    var box=document.getElementById('chatBox');
    box.innerHTML+='<div class="chat-msg user">'+msg+'</div>'; input.value='';
    var loadingId='loading_'+Date.now();
    box.innerHTML+='<div id="'+loadingId+'" class="chat-msg bot" style="color:var(--text2)">AI 思考中...</div>';
    box.scrollTop=box.scrollHeight;
    try{
        var controller=new AbortController(), timeout=setTimeout(function(){controller.abort()},35000);
        var r=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message:msg}),signal:controller.signal});
        clearTimeout(timeout); var d=await r.json();
        var loadingEl=document.getElementById(loadingId); if(loadingEl) loadingEl.remove();
        box.innerHTML+='<div class="chat-msg bot">'+d.reply+'</div>';
    }catch(e){ var loadingEl=document.getElementById(loadingId); if(loadingEl) loadingEl.textContent='请求超时，请重试~'; }
    box.scrollTop=box.scrollHeight;
}

// ===== 配置 =====
async function loadAgentConfig(){
    var r=await fetch('/api/config'); var d=await r.json();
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
    document.getElementById('tts_provider').value=tts.provider||'fish';
    document.getElementById('tts_fish_api_key').value=tts.fish_api_key||'';
    document.getElementById('tts_fish_voice').value=tts.fish_voice||'default';
    document.getElementById('tts_edge_voice').value=tts.edge_voice||'zh-CN-XiaoxiaoNeural';
    document.getElementById('tts_openai_model').value=tts.openai_tts_model||'tts-1';
    document.getElementById('tts_openai_voice').value=tts.openai_tts_voice||'alloy';
    document.getElementById('tts_vits_api').value=tts.vits_api||'';
    document.getElementById('tts_speed').value=tts.speed||1.0;
    toggleTtsProvider();
    var cf=d.content_filter||{};
    document.getElementById('cf_enabled').checked=cf.enabled||false;
    document.getElementById('cf_mode').value=cf.mode||'keyword';
    document.getElementById('cf_block_words').value=(cf.block_words||[]).join(',');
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
             fish_api_key:document.getElementById('tts_fish_api_key').value,fish_voice:document.getElementById('tts_fish_voice').value,
             edge_voice:document.getElementById('tts_edge_voice').value,vits_api:document.getElementById('tts_vits_api').value,
             openai_tts_model:document.getElementById('tts_openai_model').value,openai_tts_voice:document.getElementById('tts_openai_voice').value,
             speed:parseFloat(document.getElementById('tts_speed').value)||1.0},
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
    await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    alert('配置已保存');
}

async function reloadConfig(){
    var r=await fetch('/api/config/reload',{method:'POST'});
    var d=await r.json();
    alert(d.status==='ok'?'配置已重载':'重载失败');
}

// ===== 直播 =====
async function startLive(){ var t=document.getElementById('live_topic').value; var r=await fetch('/api/live/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({topic:t})}); var d=await r.json(); alert(d.message||'已开播'); updateLiveStatus(); }
async function endLive(){ var r=await fetch('/api/live/stop',{method:'POST'}); var d=await r.json(); alert(d.message||'已下播'); updateLiveStatus(); }
async function switchSis(){ var r=await fetch('/api/live/switch_sis',{method:'POST'}); var d=await r.json(); alert(d.message||'已切换'); updateLiveStatus(); }
async function switchSister(){ var r=await fetch('/api/live/switch_sister',{method:'POST'}); var d=await r.json(); alert(d.message||'已切换'); updateLiveStatus(); }
async function updateLiveStatus(){ var r=await fetch('/api/live/status'); var d=await r.json();
    document.getElementById('liveStatusText').textContent=d.status==='offline'?'离线':d.status==='sis'?'妹妹直播中':'姐姐直播中';
    document.getElementById('liveViewers').textContent=d.viewers; document.getElementById('liveLikes').textContent=d.likes;
}
async function startLiveFromPage(){ var topic=document.getElementById('live_topic').value; var withStream=document.getElementById('live_with_stream').checked; var r=await fetch('/api/live/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({topic:topic,stream:withStream})}); var d=await r.json(); alert(d.message||'已开播'); updateLiveStatus2(); }
async function endLiveFromPage(){ var r=await fetch('/api/live/stop',{method:'POST'}); var d=await r.json(); alert(d.message||'已下播'); updateLiveStatus2(); }
async function switchSisFromPage(){ var r=await fetch('/api/live/switch_sis',{method:'POST'}); var d=await r.json(); alert(d.message||'已切换'); updateLiveStatus2(); }
async function switchSisterFromPage(){ var r=await fetch('/api/live/switch_sister',{method:'POST'}); var d=await r.json(); alert(d.message||'已切换'); updateLiveStatus2(); }
async function updateLiveStatus2(){ var r=await fetch('/api/live/status'); var d=await r.json();
    document.getElementById('liveStatusText2').textContent=d.status==='offline'?'离线':d.status==='sis'?'妹妹直播中':'姐姐直播中';
    document.getElementById('liveViewers2').textContent=d.viewers; document.getElementById('liveLikes2').textContent=d.likes;
    var history=d.history||[]; var logHtml='';
    history.forEach(function(h){ var role=h.role==='host'?'▣':'▫'; var name=h.name||h.user_name||''; logHtml+='<div style="margin-bottom:4px;">'+role+' <b>'+name+'</b>: '+h.content+'</div>'; });
    document.getElementById('liveDanmakuLog').innerHTML=logHtml||'暂无弹幕';
}
async function saveBiliConfig(){
    var r=await fetch('/api/config'); var c=await r.json(); c.bilibili_live=c.bilibili_live||{};
    c.bilibili_live.room_id=document.getElementById('bili_room_id').value;
    c.bilibili_live.cookie=document.getElementById('bili_cookie').value;
    c.bilibili_live.uid=document.getElementById('bili_uid').value;
    c.bilibili_live.admin_users=document.getElementById('bili_admin_users').value.split(',').map(s=>s.trim()).filter(Boolean);
    c.bilibili_live.blacklist_users=document.getElementById('bili_blacklist_users').value.split(',').map(s=>s.trim()).filter(Boolean);
    await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(c)});
    alert('B站配置已保存，请重启框架使直播适配器生效');
}
async function loadBiliConfig(){
    var r=await fetch('/api/config'); var d=await r.json(); var b=d.bilibili_live||{};
    document.getElementById('bili_room_id').value=b.room_id||'';
    document.getElementById('bili_cookie').value=b.cookie||'';
    document.getElementById('bili_uid').value=b.uid||'';
    document.getElementById('bili_admin_users').value=(b.admin_users||[]).join(',');
    document.getElementById('bili_blacklist_users').value=(b.blacklist_users||[]).join(',');
}
async function saveLiveStreamConfig(){
    var r=await fetch('/api/config'); var c=await r.json(); c.live=c.live||{};
    c.live.rtmp_url=document.getElementById('live_rtmp_url').value;
    c.live.rtmp_key=document.getElementById('live_rtmp_key').value;
    c.live.ffmpeg_path=document.getElementById('live_ffmpeg_path').value||'ffmpeg';
    await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(c)});
    alert('推流配置已保存');
}

// ===== 插件 =====
async function loadPluginCards(){
    var r=await fetch('/api/plugins'); var plugins=await r.json(); var html='';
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
    var r=await fetch('/api/plugins/'+name+'/config'); var d=await r.json();
    var schema=d.schema, config={};
    for(var key in schema.properties){ var el=document.getElementById('cfg_'+name+'_'+key); config[key]=el.type==='checkbox'?el.checked:el.value; }
    await fetch('/api/plugins/'+name+'/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(config)});
    alert('配置已保存');
}
async function uploadPlugin(){
    var file=document.getElementById('pluginZip').files[0]; if(!file){ alert('请选择 ZIP 文件'); return; }
    var fd=new FormData(); fd.append('file',file);
    var resp=await fetch('/api/plugins/upload',{method:'POST',body:fd}); var result=await resp.json();
    var msg=document.getElementById('uploadMsg');
    if(resp.ok){ msg.innerHTML='<span style="color:var(--green)">已安装</span>'; document.getElementById('pluginZip').value=''; loadPluginCards(); }
    else msg.innerHTML='<span style="color:var(--red)">'+result.error+'</span>';
}
async function createPlugin(){
    var name=document.getElementById('newPluginName').value.trim(); if(!name){ alert('请输入插件名'); return; }
    var r=await fetch('/api/plugins/scaffold',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,description:''})});
    var d=await r.json(); alert(d.status==='ok'?'插件 '+name+'.py 已创建':d.error); loadPluginCards();
}

// ===== 知识库 =====
async function loadKnowledge(){
    var r=await fetch('/api/knowledge'); var docs=await r.json(); var html='';
    docs.forEach(function(d){
        html+='<div class="plugin-card"><details><summary>│ '+d.title+' <span style="font-size:0.7rem;color:var(--text2)">'+(d.tags||[]).map(function(t){return '#'+t}).join(' ')+'</span></summary><p style="margin-top:8px;white-space:pre-wrap;">'+d.content+'</p><button class="btn sm ghost" onclick="deleteKnowledge(\''+d.file+'\')" style="margin-top:8px;">× 删除</button></details></div>';
    });
    document.getElementById('knowledgeList').innerHTML=html||'<p>暂无知识</p>';
}
async function addKnowledge(){
    var title=document.getElementById('kbTitle').value.trim(), content=document.getElementById('kbContent').value.trim(), tags=document.getElementById('kbTags').value.trim();
    if(!title||!content){ alert('标题和内容不能为空'); return; }
    var r=await fetch('/api/knowledge',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:title,content:content,tags:tags})}); var d=await r.json();
    if(d.status==='ok'){ alert('添加成功'); document.getElementById('kbTitle').value=''; document.getElementById('kbContent').value=''; document.getElementById('kbTags').value=''; loadKnowledge(); }
    else alert(d.error);
}
async function deleteKnowledge(fname){ if(!confirm('确定删除？'))return; await fetch('/api/knowledge/'+fname,{method:'DELETE'}); loadKnowledge(); }

// ===== VMC 测试 =====
async function testVmcConnection(){
    var ip=document.getElementById('vmc_ip').value.trim();
    var port=parseInt(document.getElementById('vmc_port').value)||39539;
    var resultEl=document.getElementById('vmc_test_result');
    resultEl.textContent='│ 测试中...'; resultEl.style.color='var(--text2)';
    try{
        var resp=await fetch('/api/vmc/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ip:ip,port:port})});
        var data=await resp.json();
        if(data.success){ resultEl.textContent='● 连接成功！'; resultEl.style.color='var(--green)'; }
        else { resultEl.textContent='× '+data.message; resultEl.style.color='var(--red)'; }
    }catch(e){ resultEl.textContent='× 测试失败: '+e.message; resultEl.style.color='var(--red)'; }
}

// ===== Minecraft 游戏 =====
async function loadMinecraftConfig(){
    var r=await fetch('/api/minecraft/config'); var d=await r.json();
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
    var r=await fetch('/api/minecraft/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    var result=await r.json();
    document.getElementById('mcConfigStatus').textContent=result.status==='ok'?'● 已保存':'× 失败';
}
async function loadPackList(){
    var r=await fetch('/api/minecraft/packs'); var packs=await r.json(); var html='';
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
    if(!fileInput.files.length){ alert('请选择 ZIP 文件'); return; }
    var fd=new FormData(); fd.append('file',fileInput.files[0]);
    var r=await fetch('/api/minecraft/packs',{method:'POST',body:fd});
    var result=await r.json();
    if(r.ok){ alert('上传成功'); loadPackList(); } else { alert('失败：'+result.error); }
}
async function deletePack(name){
    if(!confirm('确定删除 '+name+' ？')) return;
    var r=await fetch('/api/minecraft/packs/'+name,{method:'DELETE'});
    if(r.ok){ loadPackList(); } else { alert('删除失败'); }
}
async function updateMcBridgeStatus(){
    try{
        var r=await fetch('/api/minecraft/bridge'); var d=await r.json();
        var names={spawn:'在服务器中',login:'登录中',offline:'离线',end:'已断开',kicked:'被踢出',error:'出错',connecting:'连接中'};
        document.getElementById('mcBridgeCount').textContent=d.bridge_connected?('● 已连接（'+d.bridges+'）'):'× 未连接（请运行 mc启动.bat）';
        var b=d.bot||{};
        document.getElementById('mcBotState').textContent=(names[b.state]||b.state||'-')+(b.detail?('：'+b.detail):'')+(b.server?(' @ '+b.server):'');
    }catch(e){ document.getElementById('mcBridgeCount').textContent='读取失败'; }
}
async function sendMcCommand(){
    var cmd=document.getElementById('mcCommand').value.trim(); var out=document.getElementById('mcCommandResult');
    if(!cmd){ out.textContent='请输入指令'; return; }
    out.textContent='执行中...';
    try{
        var r=await fetch('/api/minecraft/command',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({command:cmd})});
        var d=await r.json();
        if(d.success){ out.textContent='● 已执行 '+d.command+((d.output&&d.output.length)?('\n服务器回应：\n'+d.output.join('\n')):'\n（服务器没有回应消息）'); }
        else{ out.textContent='× 失败：'+(d.error||('HTTP '+r.status)); }
    }catch(e){ out.textContent='× 请求失败：'+e; }
    updateMcBridgeStatus();
}
function refreshMcBridgeStatus(){ updateMcBridgeStatus(); }

// ===== 新增：Minecraft 实时状态更新 =====
async function updateMcStatus(){
    try {
        var r = await fetch('/api/minecraft/status');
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
        document.getElementById('mc_health').textContent = data.health || '-';
        document.getElementById('mc_food').textContent = data.food || '-';
        document.getElementById('mc_gamemode').textContent = data.game_mode || '-';
        var players = (data.nearby_players || []).map(p => p.name).join(', ') || '无';
        document.getElementById('mc_players').textContent = players;
        document.getElementById('mc_connected').textContent = data.connected ? '●' : '×';
    } catch(e) {
        console.warn('获取 Minecraft 状态失败', e);
    }
}

// ===== 初始化 =====
var savedTheme=localStorage.getItem('mybot_theme')||'light'; theme=savedTheme;
document.body.classList.toggle('dark-mode',savedTheme==='dark');
loadProviders();
loadStatus();
loadAgentConfig();
loadLogs();

setInterval(loadStatus,3000);
setInterval(loadLogs,2000);
setInterval(updateLiveStatus,5000);
setInterval(updateLiveStatus2,3000);
setInterval(function(){ if(currentTab==='plugins') loadPluginCards(); },5000);
setInterval(function(){ if(currentTab==='stats') loadStats(); },3000);
setInterval(function(){ if(currentTab==='game'){ loadPackList(); updateMcBridgeStatus(); updateMcStatus(); } },10000);

// ===== 背景动画 =====
var bgBlur=document.getElementById('bgBlur');
var mx=innerWidth/2, my=innerHeight/2;
document.addEventListener('mousemove',function(e){ mx=e.clientX; my=e.clientY; });
function anim(){
    bgBlur.style.background='radial-gradient(ellipse at '+(mx/innerWidth*100)+'% '+(my/innerHeight*100)+'%, rgba(167,139,250,0.2) 0%, transparent 60%), radial-gradient(ellipse at '+((mx/innerWidth*100+20)%100)+'% '+((my/innerHeight*100-15)%100)+'%, rgba(52,211,153,0.12) 0%, transparent 50%), radial-gradient(ellipse at '+((mx/innerWidth*100-15)%100)+'% '+((my/innerHeight*100+20)%100)+'%, rgba(248,113,113,0.12) 0%, transparent 50%)';
    requestAnimationFrame(anim);
}
anim();
</script>
</body>
</html>"""

@app.get("/login", response_class=HTMLResponse)
def login_page():
    return HTMLResponse(LOGIN_PAGE.replace("__ERROR__", ""))


@app.post("/login")
async def login_submit(request: Request):
    from urllib.parse import parse_qs
    body = (await request.body()).decode("utf-8", errors="ignore")
    token = (parse_qs(body).get("token") or [""])[0]
    if not verify_login_token(token):
        await asyncio.sleep(1)  # 减缓暴力尝试
        return HTMLResponse(LOGIN_PAGE.replace("__ERROR__", '<div class="err">令牌错误</div>'), status_code=401)
    resp = RedirectResponse("/", status_code=303)
    resp.headers.append("set-cookie", session_cookie_header())
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.headers.append("set-cookie", session_cookie_header(clear=True))
    return resp


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return HTMLResponse(HTML_CONTENT)

# ============================================================
# 启动入口
# ============================================================
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)