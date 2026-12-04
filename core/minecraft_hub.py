"""
Minecraft 中转（/ws/minecraft）

链路：
    MyBot（AI、工具、控制台）
        │  role=adapter（Python 适配器）  /  进程内直接调用（控制台接口、AI 工具）
        ▼
    MinecraftHub（本模块，挂在 Web 服务的 /ws/minecraft 上）
        │  role=bridge
        ▼
    Node 桥接器 index.js（mineflayer 机器人）──► Minecraft 服务器

旧版的 /ws/minecraft 只 receive_text() 然后丢掉，桥接器和适配器互相收不到任何消息；
控制台发指令用了 Starlette 不存在的 conn.send(str)，异常被吞掉后照样返回 ok。

协议（JSON 文本帧）：
- 请求：{"type": "send_command" | "send_chat" | "move_to" | ..., "id": "可选，需要结果时带上", ...}
- 结果：{"type": "result", "id": "...", "success": true/false, "data": ..., "error": "..."}
- 桥接器状态：{"type": "bot_status", "state": "login|spawn|end|kicked|error", "detail": "..."}
- 中转下发：{"type": "config", "minecraft": {...}}（桥接器连上时、配置保存后）
            {"type": "bridge_status", "connected": bool, ...}（发给适配器）
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Callable, Dict, Optional, Set

logger = logging.getLogger(__name__)


class MinecraftHub:
    def __init__(self, config_provider: Optional[Callable[[], dict]] = None):
        self.bridges: Set = set()
        self.adapters: Set = set()
        self._pending: Dict[str, asyncio.Future] = {}
        self._config_provider = config_provider
        self.bot_state = {"state": "offline", "detail": "", "username": "", "server": "", "since": 0.0}
        self.last_error = ""

    # ---------- 状态 ----------
    def status(self) -> dict:
        return {
            "bridge_connected": bool(self.bridges),
            "bridges": len(self.bridges),
            "adapters": len(self.adapters),
            "bot": dict(self.bot_state),
            "bot_online": self.bot_state.get("state") == "spawn" and bool(self.bridges),
            "last_error": self.last_error,
        }

    def bridge_config(self) -> dict:
        cfg = {}
        if self._config_provider:
            try:
                cfg = dict(self._config_provider() or {})
            except Exception as e:
                logger.warning("[MC中转] 读取 minecraft 配置失败: %s", e)
        keys = ("host", "port", "username", "auth", "version", "reconnect_delay", "command_output_wait")
        return {k: cfg[k] for k in keys if k in cfg and cfg[k] not in (None, "")}

    # ---------- 连接处理 ----------
    async def handle(self, websocket, role: str):
        role = "adapter" if role == "adapter" else "bridge"   # 没写 role 的旧版桥接器按 bridge 处理
        group = self.bridges if role == "bridge" else self.adapters
        group.add(websocket)
        logger.info("[MC中转] %s 已连接（桥接器 %d，适配器 %d）", role, len(self.bridges), len(self.adapters))
        try:
            if role == "bridge":
                await self._safe_send(websocket, {"type": "config", "minecraft": self.bridge_config()})
                await self._notify_adapters()
            else:
                await self._safe_send(websocket, {"type": "bridge_status", **self.status()})
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except (TypeError, ValueError):
                    logger.warning("[MC中转] 收到非 JSON 消息，已忽略: %.80s", raw)
                    continue
                if not isinstance(msg, dict):
                    continue
                try:
                    if role == "bridge":
                        await self._from_bridge(msg)
                    else:
                        await self._from_adapter(websocket, msg)
                except Exception as e:
                    logger.exception("[MC中转] 处理消息出错，已跳过: %s", e)
        except Exception as e:
            # WebSocketDisconnect 或网络错误：连接结束
            logger.info("[MC中转] %s 断开: %s", role, e.__class__.__name__)
        finally:
            group.discard(websocket)
            if role == "bridge":
                if not self.bridges:
                    self.bot_state.update(state="offline", detail="桥接器已断开", since=time.time())
                    # 等待中的请求直接失败，不要让调用方傻等超时
                    for fut in list(self._pending.values()):
                        if not fut.done():
                            fut.set_result({"success": False, "error": "桥接器已断开"})
                await self._notify_adapters()

    async def _from_bridge(self, msg: dict):
        t = msg.get("type")
        if t == "bot_status":
            self.bot_state.update(state=str(msg.get("state", "")), detail=str(msg.get("detail", "")),
                                  username=str(msg.get("username", self.bot_state.get("username", ""))),
                                  server=str(msg.get("server", self.bot_state.get("server", ""))),
                                  since=time.time())
            if msg.get("state") in ("kicked", "error", "end"):
                self.last_error = f"{msg.get('state')}: {msg.get('detail', '')}"
            await self._notify_adapters()
        elif t in ("ready", "login"):   # 兼容旧桥接器
            self.bot_state.update(state="spawn", detail=str(msg.get("message", "")), since=time.time())
        if t == "result" and msg.get("id") in self._pending:
            fut = self._pending.pop(msg["id"])
            if not fut.done():
                fut.set_result(msg)
        # 所有桥接器消息都转发给适配器（游戏聊天、玩家进出、位置、结果……）
        await self._broadcast(self.adapters, msg)

    async def _from_adapter(self, websocket, msg: dict):
        if not self.bridges:
            if msg.get("id"):
                await self._safe_send(websocket, {"type": "result", "id": msg["id"], "success": False,
                                                  "error": "Minecraft 桥接器未连接（请先运行 index.js / mc启动.bat）"})
            return
        await self._broadcast(self.bridges, msg)

    async def _notify_adapters(self):
        await self._broadcast(self.adapters, {"type": "bridge_status", **self.status()})

    # ---------- 进程内调用（控制台接口、AI 工具） ----------
    async def request(self, payload: dict, timeout: float = 8.0) -> dict:
        """
        发一个请求给桥接器并等待它回报的真实结果。
        返回 {"success": bool, "data": ..., "error": "..."}；没有桥接器、超时都会如实返回失败。
        """
        if not self.bridges:
            return {"success": False, "error": "Minecraft 桥接器未连接（请先运行 index.js / mc启动.bat）"}
        if self.bot_state.get("state") != "spawn" and payload.get("type") != "ping":
            return {"success": False, "error": f"机器人未在服务器中（状态：{self.bot_state.get('state')}"
                                               f"{'，' + self.bot_state['detail'] if self.bot_state.get('detail') else ''}）"}
        rid = uuid.uuid4().hex[:12]
        payload = {**payload, "id": rid}
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        sent = await self._broadcast(self.bridges, payload)
        if not sent:
            self._pending.pop(rid, None)
            return {"success": False, "error": "发送到桥接器失败"}
        try:
            res = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            return {"success": False, "error": f"桥接器 {timeout:.0f} 秒内没有回应"}
        finally:
            self._pending.pop(rid, None)
        return {"success": bool(res.get("success")), "data": res.get("data"), "error": res.get("error", "")}

    async def push_config(self):
        """配置保存后推给桥接器，桥接器会用新地址重新进服"""
        await self._broadcast(self.bridges, {"type": "config", "minecraft": self.bridge_config()})

    # ---------- 工具 ----------
    async def _safe_send(self, ws, msg: dict) -> bool:
        try:
            await ws.send_text(json.dumps(msg, ensure_ascii=False))
            return True
        except Exception as e:
            self.last_error = f"发送失败: {e}"
            return False

    async def _broadcast(self, group: Set, msg: dict) -> int:
        ok = 0
        for ws in list(group):
            if await self._safe_send(ws, msg):
                ok += 1
            else:
                group.discard(ws)
        return ok
