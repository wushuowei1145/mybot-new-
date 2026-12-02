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
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from typing import Literal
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
_work_manager = None


def get_work_manager():
    global _work_manager
    if _work_manager is None:
        from core.workflow import WorkManager
        settings = (load_config() or {}).get("work_mode", {})
        _work_manager = WorkManager(max_rounds=settings.get("max_rounds", 8),
                                    max_seconds=settings.get("max_seconds", 180))
    return _work_manager


def get_work_backend(reload=False):
    from plugins.agent_plugin import agent
    if reload:
        agent.reload()
    return agent.sub_ai


class WorkRequest(BaseModel):
    mode: Literal["work"]
    goal: str = Field(min_length=1, max_length=6000)


@app.get("/api/work/tasks")
async def list_work_tasks():
    backend = get_work_backend()
    enabled = (load_config() or {}).get("work_mode", {}).get("enabled", True)
    return {"tasks": get_work_manager().listing(), "enabled": bool(enabled),
            "configured": bool(backend and backend.client and backend.model), "mode": "work",
            "executor": {"role": "sub_ai", "model": backend.model if backend else ""}}


@app.post("/api/work/tasks", status_code=202)
async def start_work_task(data: WorkRequest):
    if not (load_config() or {}).get("work_mode", {}).get("enabled", True):
        return JSONResponse(status_code=403, content={"error": "工作模式已在配置中关闭"})
    backend = get_work_backend(reload=True)
    if not backend or not backend.client or not backend.model:
        return JSONResponse(status_code=503, content={"error": "请先配置子 AI 的工作模型（llm_sub_model）和 API Key，并重新加载配置"})
    try:
        return get_work_manager().start(data.goal, backend, data.mode,
                                        executor={"role": "sub_ai", "model": backend.model})
    except ValueError as error:
        return JSONResponse(status_code=400, content={"error": str(error)})
    except RuntimeError as error:
        return JSONResponse(status_code=429, content={"error": str(error)})


@app.get("/api/work/tasks/{task_id}")
async def get_work_task(task_id: str):
    task = get_work_manager().get(task_id)
    return task if task else JSONResponse(status_code=404, content={"error": "未找到任务"})


@app.post("/api/work/tasks/{task_id}/cancel")
async def cancel_work_task(task_id: str):
    try:
        return await get_work_manager().cancel(task_id)
    except KeyError:
        return JSONResponse(status_code=404, content={"error": "未找到任务"})


@app.get("/api/work/tasks/{task_id}/artifacts/{filename:path}")
async def download_work_artifact(task_id: str, filename: str):
    import hashlib
    from core.workflow import Workspace
    manager = get_work_manager()
    task = manager.get(task_id)
    if not task or filename not in {a["path"] for a in task["artifacts"]}:
        return JSONResponse(status_code=404, content={"error": "未找到任务产物"})
    try:
        file = Workspace(manager.root / task_id / "files").path(filename)
        if not file.is_file():
            raise ValueError("文件不存在")
        artifact = next(a for a in task["artifacts"] if a["path"] == filename)
        if file.stat().st_size > 200000 or hashlib.sha256(file.read_bytes()).hexdigest() != artifact["sha256"]:
            return JSONResponse(status_code=409, content={"error": "产物已变化，请重新检查后下载"})
        return FileResponse(file, filename=file.name, media_type="application/octet-stream",
                            headers={"Cache-Control": "no-store"})
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "无效的产物路径"})


@app.on_event("shutdown")
async def stop_work_tasks():
    if _work_manager is not None:
        await _work_manager.shutdown()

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
minecraft_connections = []

@app.websocket("/ws/minecraft")
async def websocket_minecraft(websocket: WebSocket):
    await websocket.accept()
    minecraft_connections.append(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        if websocket in minecraft_connections:
            minecraft_connections.remove(websocket)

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
    return {"status": "ok"}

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
    data = await request.json()
    command = data.get("command", "")
    if not command:
        return {"error": "缺少 command 参数"}
    if not minecraft_connections:
        return {"error": "没有 Minecraft 桥接器连接"}
    for conn in minecraft_connections:
        try:
            await conn.send(json.dumps({
                "type": "send_command",
                "command": command
            }))
        except:
            pass
    return {"status": "ok"}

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
        return {"error": "Minecraft 适配器未加载"}
    # 组装状态
    state = mc_adapter.ai_state.copy()
    state["nearby_players"] = mc_adapter.nearby_players
    state["connected"] = mc_adapter.websocket is not None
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
    ai_state = {"configured": False, "model": ""}
    agent_plugin = bot.plugin_manager.get_plugin("agent_plugin")
    if agent_plugin:
        try:
            from plugins.agent_plugin import agent
            if agent:
                main_tokens, sub_tokens = agent.get_token_usage()
                ai_state = {"configured": agent.main_ai is not None,
                            "model": agent.main_ai.model if agent.main_ai else ""}
        except:
            pass
    return {
        "system": bot.get_system_info(),
        "adapters": bot.get_adapters_status(),
        "plugins": bot.get_plugins_info(),
        "stats": stats,
        "ai": ai_state,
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
DASHBOARD_TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "dashboard.html"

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
    return HTMLResponse(DASHBOARD_TEMPLATE.read_text(encoding="utf-8"))

# ============================================================
# 启动入口
# ============================================================
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
