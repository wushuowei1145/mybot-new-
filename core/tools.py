# core/tools.py
import ast
import os
import math
import operator
import requests
import asyncio
import aiohttp
from datetime import datetime
from typing import Optional

# ==================== 工具元数据 ====================
TOOLS_META = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "查询指定城市的实时天气",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "城市名，如 北京、上海"}
                },
                "required": ["city"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "calculate",
            "description": "计算数学表达式",
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {"type": "string", "description": "数学表达式，如 1+2*3"}
                },
                "required": ["expression"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_current_time",
            "description": "获取当前日期和时间",
            "parameters": {}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "在互联网上搜索信息",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"}
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "update_affection",
            "description": "根据对话内容判断是否增减用户好感度。正常愉快的交流可以+0.1，对方表现出特别喜欢或积极互动可以+0.2，对方骚扰、辱骂、不尊重等负面行为可以-0.1到-0.3。每10轮对话大约增减0.1是比较合理的节奏。",
            "parameters": {
                "type": "object",
                "properties": {
                    "delta": {
                        "type": "number",
                        "description": "好感度变化值，正数为增加，负数为减少"
                    }
                },
                "required": ["delta"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "play_animation",
            "description": "切换VRM皮套的动画。可选动画：idle(待机), greet(打招呼), dance1(舞蹈1), dance2(舞蹈2), kami(萝莉神降临), doodle(Doodle Dance)。当用户要求跳舞或做动作时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "animation_id": {
                        "type": "string",
                        "enum": ["idle", "greet", "dance1", "dance2", "kami", "doodle"],
                        "description": "动画ID"
                    }
                },
                "required": ["animation_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "minecraft_command",
            "description": "在 Minecraft 联机服务器中执行一条游戏指令（如 /tp, /give, /say 等），AI 可以调用此工具来操作游戏。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要执行的指令，不需要加斜杠（例如 'tp @p 100 64 200'）"
                    }
                },
                "required": ["command"]
            }
        }
    },
    # ========== 新增高阶 Minecraft 工具 ==========
    {
        "type": "function",
        "function": {
            "name": "mc_move_to",
            "description": "让 AI 玩家移动到指定坐标",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "z": {"type": "number"}
                },
                "required": ["x", "y", "z"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "mc_break_block",
            "description": "破坏指定位置的方块",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "z": {"type": "number"}
                },
                "required": ["x", "y", "z"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "mc_place_block",
            "description": "在指定位置放置一个方块",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "z": {"type": "number"},
                    "block": {"type": "string", "description": "方块 ID，如 'stone'"}
                },
                "required": ["x", "y", "z", "block"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "mc_equip_item",
            "description": "装备指定物品到主手",
            "parameters": {
                "type": "object",
                "properties": {
                    "item": {"type": "string", "description": "物品名，如 'diamond_sword'"}
                },
                "required": ["item"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "mc_chat_to",
            "description": "私聊某位玩家",
            "parameters": {
                "type": "object",
                "properties": {
                    "player": {"type": "string"},
                    "message": {"type": "string"}
                },
                "required": ["player", "message"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "mc_get_position",
            "description": "获取当前 AI 玩家坐标",
            "parameters": {}
        }
    },
]

# ==================== 工具实现 ====================

WEATHER_API_KEY: Optional[str] = None

def get_weather(city: str) -> str:
    if WEATHER_API_KEY:
        try:
            geo_url = "https://geoapi.qweather.com/v2/city/lookup"
            params = {"location": city, "key": WEATHER_API_KEY}
            geo_resp = requests.get(geo_url, params=params, timeout=5)
            geo_data = geo_resp.json()
            if geo_data.get("code") == "200" and geo_data.get("location"):
                city_id = geo_data["location"][0]["id"]
                weather_url = "https://devapi.qweather.com/v7/weather/now"
                weather_params = {"location": city_id, "key": WEATHER_API_KEY}
                weather_resp = requests.get(weather_url, params=weather_params, timeout=5)
                weather_data = weather_resp.json()
                if weather_data.get("code") == "200":
                    now = weather_data["now"]
                    return (
                        f"{city}当前天气：{now['text']}，气温{now['temp']}°C，"
                        f"体感{now['feelsLike']}°C，{now['windDir']}风{now['windScale']}级，"
                        f"湿度{now['humidity']}%"
                    )
            return f"查询{city}天气失败，请检查城市名"
        except Exception as e:
            return f"天气查询出错: {e}"
    else:
        return f"{city}当前天气：晴，气温25°C，湿度40%（模拟数据，配置API Key后可获取真实天气）"

# ---------- 安全数学表达式解析（AST 白名单，不使用 eval） ----------
_ALLOWED_BIN_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_ALLOWED_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_ALLOWED_FUNCS = {
    name: getattr(math, name) for name in
    ("sqrt", "sin", "cos", "tan", "asin", "acos", "atan", "atan2",
     "log", "log2", "log10", "exp", "fabs", "ceil", "floor",
     "degrees", "radians", "pow")
}
_ALLOWED_CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf}


def _safe_math_eval_node(node):
    if isinstance(node, ast.Expression):
        return _safe_math_eval_node(node.body)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)):
            return node.value
        raise ValueError("仅允许数字常量")
    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BIN_OPS:
        left = _safe_math_eval_node(node.left)
        right = _safe_math_eval_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 64:
            raise ValueError("指数过大")
        return _ALLOWED_BIN_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_UNARY_OPS:
        return _ALLOWED_UNARY_OPS[type(node.op)](_safe_math_eval_node(node.operand))
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in _ALLOWED_FUNCS:
            func = _ALLOWED_FUNCS[node.func.id]
        elif (isinstance(node.func, ast.Attribute)
              and isinstance(node.func.value, ast.Name)
              and node.func.value.id == "math"
              and node.func.attr in _ALLOWED_FUNCS):
            func = _ALLOWED_FUNCS[node.func.attr]
        else:
            raise ValueError("仅允许调用 math 数学函数")
        if node.keywords:
            raise ValueError("不支持关键字参数")
        args = [_safe_math_eval_node(a) for a in node.args]
        return func(*args)
    if isinstance(node, ast.Attribute):
        # 允许 math.pi / math.e / math.tau / math.inf 等常量访问
        if (isinstance(node.value, ast.Name) and node.value.id == "math"
                and node.attr in _ALLOWED_CONSTS):
            return _ALLOWED_CONSTS[node.attr]
        raise ValueError("仅允许访问 math 数学常量")
    if isinstance(node, ast.Name):
        if node.id in _ALLOWED_CONSTS:
            return _ALLOWED_CONSTS[node.id]
        raise ValueError(f"未知变量: {node.id}")
    raise ValueError(f"不允许的表达式语法: {type(node).__name__}")


def calculate(expression: str) -> str:
    """计算数学表达式（AST 白名单解析，不使用 eval）"""
    try:
        result = _safe_math_eval_node(ast.parse(expression, mode="eval"))
        return f"计算结果：{result}"
    except Exception as e:
        return f"计算出错：{str(e)}"

def get_current_time() -> str:
    now = datetime.now()
    return f"当前时间：{now.strftime('%Y年%m月%d日 %H:%M:%S')}，星期{['一','二','三','四','五','六','日'][now.weekday()]}"

def web_search(query: str) -> str:
    try:
        from duckduckgo_search import DDGS
        with DDGS() as ddgs:
            results = list(ddgs.text(query, max_results=3))
            if results:
                lines = []
                for i, r in enumerate(results, 1):
                    lines.append(f"{i}. {r['title']}\n   {r['body'][:200]}\n   {r['href']}")
                return "搜索结果：\n" + "\n\n".join(lines)
            return f"未找到关于 '{query}' 的搜索结果"
    except Exception as e:
        return f"搜索出错: {e}"

def update_affection(delta: float) -> str:
    """好感度更新工具（由 AgentManager 拦截处理）"""
    return f"好感度变化：{delta}"

def _internal_auth_headers() -> dict:
    """内部调用本机 Web API 时附带管理令牌（Web 控制台已启用鉴权）"""
    return {"X-MyBot-Token": os.environ.get("MYBOT_ADMIN_TOKEN", "")}


def play_animation(animation_id: str) -> str:
    """
    切换 VRM 皮套的动画。
    animation_id 可选值：idle, greet, dance1, dance2, kami, doodle
    """
    async def _send():
        try:
            async with aiohttp.ClientSession() as session:
                await session.post(
                    "http://127.0.0.1:8000/api/avatar/control",
                    headers=_internal_auth_headers(),
                    json={"animation": animation_id},
                    timeout=aiohttp.ClientTimeout(total=1)
                )
        except Exception as e:
            print(f"[动画] 请求失败: {e}")

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_send())
        return f"正在切换到动画: {animation_id}"
    except RuntimeError:
        asyncio.run(_send())
        return f"已切换到动画: {animation_id}"

async def _mc_request(payload: dict, ok_text, timeout: float = 10.0) -> str:
    """
    通过进程内的 Minecraft 中转把请求发给桥接器，等待并返回真实结果。
    旧版这些工具都是 create_task 发出去就返回“已执行”，失败了 AI 也不知道。
    """
    try:
        from core.web_server import mc_hub
    except Exception as e:
        return f"失败：Minecraft 中转不可用（{e}）"
    res = await mc_hub.request(payload, timeout=timeout)
    if not res["success"]:
        return f"失败：{res.get('error') or '未知错误'}"
    return ok_text(res.get("data") or {}) if callable(ok_text) else ok_text


async def minecraft_command(command: str) -> str:
    """在 Minecraft 服务器执行一条指令（不需要加斜杠），返回服务器的真实回应"""
    cmd = str(command or "").strip().lstrip("/")
    if not cmd:
        return "失败：指令为空"

    def ok(d):
        out = d.get("output") or []
        return f"已执行 /{cmd}" + (f"，服务器回应：{' | '.join(out)}" if out else "（服务器无回应消息）")
    return await _mc_request({"type": "send_command", "command": cmd}, ok)

# ==================== 新增 Minecraft 高阶工具实现 ====================
_agent_instance = None

def set_agent(agent):
    global _agent_instance
    _agent_instance = agent

def get_agent():
    return _agent_instance

async def mc_move_to(x: float, y: float, z: float) -> str:
    """移动到指定坐标（返回“已出发”，到达与否由桥接器另行汇报）"""
    return await _mc_request({"type": "move_to", "x": x, "y": y, "z": z},
                             lambda d: f"已出发前往 ({x}, {y}, {z})，距离约 {d.get('distance', '?')} 格")


async def mc_break_block(x: float, y: float, z: float) -> str:
    """破坏方块"""
    return await _mc_request({"type": "break_block", "x": x, "y": y, "z": z},
                             lambda d: f"已挖掉 ({x}, {y}, {z}) 的 {d.get('block', '方块')}", timeout=20)


async def mc_place_block(x: float, y: float, z: float, block: str) -> str:
    """放置方块"""
    return await _mc_request({"type": "place_block", "x": x, "y": y, "z": z, "block": block},
                             f"已在 ({x}, {y}, {z}) 放置 {block}", timeout=15)


async def mc_equip_item(item: str) -> str:
    """装备物品"""
    return await _mc_request({"type": "equip_item", "item": item}, f"已装备 {item}")


async def mc_chat_to(player: str, message: str) -> str:
    """私聊玩家"""
    return await _mc_request({"type": "tell", "player": player, "message": message}, f"已私聊 {player}")


def mc_get_position() -> str:
    """获取当前位置"""
    agent = get_agent()
    if agent and agent.mc_adapter:
        if not agent.mc_adapter.bridge.get("bot_online"):
            return "失败：机器人当前不在服务器中，位置未知"
        pos = agent.mc_adapter.ai_state.get('position', (0, 0, 0))
        return f"当前位置：({pos[0]:.1f}, {pos[1]:.1f}, {pos[2]:.1f})"
    return "失败：Minecraft 适配器未启用"

# ==================== 工具映射 ====================
TOOL_MAP = {
    "get_weather": get_weather,
    "calculate": calculate,
    "get_current_time": get_current_time,
    "web_search": web_search,
    "update_affection": update_affection,
    "play_animation": play_animation,
    "minecraft_command": minecraft_command,
    "mc_move_to": mc_move_to,
    "mc_break_block": mc_break_block,
    "mc_place_block": mc_place_block,
    "mc_equip_item": mc_equip_item,
    "mc_chat_to": mc_chat_to,
    "mc_get_position": mc_get_position,
}