# adapters/minecraft_player_adapter.py
import asyncio
import json
import logging
import uuid
import websockets
from core.adapter import Adapter
from core.event import PrivateMessageEvent, EventType

logger = logging.getLogger(__name__)


class MinecraftPlayerAdapter(Adapter):
    """
    连接 MyBot 中转 /ws/minecraft（role=adapter），接收桥接器转发来的游戏事件，
    并把 AI 的发言/动作发给桥接器。所有发送都返回桥接器回报的真实结果。
    """
    def __init__(self, ws_url="ws://127.0.0.1:8000/ws/minecraft?role=adapter"):
        super().__init__(platform_name="minecraft_player")
        if "role=" not in ws_url:
            ws_url += ("&" if "?" in ws_url else "?") + "role=adapter"
        self.ws_url = ws_url
        self.websocket = None
        self.agent = None  # 由外部注入 AgentManager
        self._pending = {}
        self.bridge = {"bridge_connected": False, "bot_online": False, "bot": {}}

        # AI 自身状态
        self.ai_state = {
            "username": "MyBot_AI",
            "position": (0, 0, 0),
            "yaw": 0.0,
            "pitch": 0.0,
            "health": 20,
            "food": 20,
            "game_mode": "survival",
            "inventory": [],
            "equipment": {}
        }
        self.nearby_players = []

    async def start(self):
        print(f"⛏️ Minecraft 适配器启动，连接 {self.ws_url.split('?', 1)[0]} ...")
        while True:
            try:
                async with websockets.connect(self.ws_url) as ws:
                    self.websocket = ws
                    print("✅ Minecraft WebSocket 已连接")
                    async for raw_msg in ws:
                        # 单条消息出错只记日志，不断开连接
                        try:
                            data = json.loads(raw_msg)
                            if isinstance(data, dict):
                                await self._handle_game_event(data)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            logger.exception("[Minecraft] 处理游戏消息出错，已跳过: %s", e)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"❌ Minecraft 中转连接断开: {e}，5秒后重连...")
            self.websocket = None
            self.bridge["bridge_connected"] = False
            self.bridge["bot_online"] = False
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_result({"success": False, "error": "与 MyBot 中转的连接已断开"})
            await asyncio.sleep(5)

    async def _handle_game_event(self, data):
        evt = data.get('type')
        if evt == 'result':
            fut = self._pending.pop(data.get('id'), None)
            if fut and not fut.done():
                fut.set_result(data)
            return
        if evt == 'bridge_status':
            self.bridge = {k: data.get(k) for k in ("bridge_connected", "bot_online", "bot", "last_error")}
            bot = data.get("bot") or {}
            if bot.get("username"):
                self.ai_state["username"] = bot["username"]
            return
        if evt == 'chat':
            username = data.get('username')
            message = data.get('message')
            if username == self.ai_state.get('username'):
                return
            event = PrivateMessageEvent(
                type=EventType.MESSAGE_PRIVATE,
                platform=self.platform_name,
                user_id=username,
                user_name=username,
                message=message,
                adapter=self
            )
            await self._emit_event(event)

        elif evt == 'player_joined':
            username = data.get('username')
            if self.agent and self.agent.behavior_config.get('proactive', False):
                asyncio.create_task(self._auto_greet(username))

        elif evt == 'player_left':
            username = data.get('username')
            self.nearby_players = [p for p in self.nearby_players if p['name'] != username]

        elif evt == 'ai_position':
            pos = data.get('position', [0,0,0])
            self.ai_state['position'] = tuple(pos)
            self.ai_state['yaw'] = data.get('yaw', 0)
            self.ai_state['pitch'] = data.get('pitch', 0)

        elif evt == 'nearby_players':
            self.nearby_players = data.get('players', [])

        elif evt == 'health_update':
            self.ai_state['health'] = data.get('health', 20)
            self.ai_state['food'] = data.get('food', 20)

        elif evt == 'inventory_update':
            self.ai_state['inventory'] = data.get('inventory', [])
            self.ai_state['equipment'] = data.get('equipment', {})

        elif evt == 'gamemode_update':
            self.ai_state['game_mode'] = data.get('gamemode', 'survival')

    async def _auto_greet(self, username):
        if not self.agent:
            return
        resp = await self.agent.main_ai.chat(
            f"新玩家 {username} 加入了游戏，请用一句话欢迎（20字以内）"
        )
        reply = resp.get('content', f'欢迎 {username} 来到我的世界~')
        await self.send_message("public", reply)

    async def request(self, payload: dict, timeout: float = 10.0) -> dict:
        """发请求给桥接器并等待真实结果：{"success": bool, "data": ..., "error": "..."}"""
        if not self.websocket:
            return {"success": False, "error": "未连接到 MyBot 的 Minecraft 中转"}
        rid = uuid.uuid4().hex[:12]
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self.websocket.send(json.dumps({**payload, "id": rid}, ensure_ascii=False))
            res = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            return {"success": False, "error": f"桥接器 {timeout:.0f} 秒内没有回应"}
        except Exception as e:
            return {"success": False, "error": f"发送失败: {e}"}
        finally:
            self._pending.pop(rid, None)
        return {"success": bool(res.get("success")), "data": res.get("data"), "error": res.get("error", "")}

    async def send_message(self, target: str, message: str) -> dict:
        """
        target：public（公屏）、player_<名字>（私聊）、command_<指令>、
        private_<名字>（AI 插件回复游戏内玩家时用，发到公屏并带上对方名字）
        """
        if target.startswith("player_"):
            payload = {"type": "tell", "player": target[7:], "message": message}
        elif target.startswith("command_"):
            payload = {"type": "send_command", "command": target[8:]}
        elif target.startswith("private_"):
            payload = {"type": "send_chat", "message": f"@{target[8:]} {message}"}
        else:
            payload = {"type": "send_chat", "message": message}
        res = await self.request(payload)
        if not res["success"]:
            logger.warning("[Minecraft] 发送失败（%s）: %s", target, res["error"])
        return res

    async def send_action(self, action_type: str, timeout: float = 15.0, **kwargs) -> dict:
        return await self.request({"type": action_type, **kwargs}, timeout=timeout)

    async def stop(self):
        if self.websocket:
            await self.websocket.close()