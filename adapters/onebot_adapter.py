import json
import re
import asyncio
import logging
import traceback
import websockets
from typing import Optional
from core.adapter import Adapter
from core.event import (
    BaseEvent, EventType,
    PrivateMessageEvent, GroupMessageEvent
)


logger = logging.getLogger(__name__)

# 匹配一个 @ 的 CQ 码，例如 [CQ:at,qq=123456] 或 [CQ:at,qq=123456,name=xxx]
AT_CQ_RE = re.compile(r"\[CQ:at,qq=([^,\]]+)[^\]]*\]")


class OneBotAdapter(Adapter):
    def __init__(self, ws_url: str = "ws://127.0.0.1:6700"):
        super().__init__(platform_name="onebot")
        self.ws_url = ws_url
        self.ws = None
        self.self_id = ""          # 机器人自己的 QQ 号，从 OneBot 事件的 self_id 字段获得

    async def start(self):
        print(f"[OneBot] 连接 {self.ws_url} ...")
        while True:
            try:
                async with websockets.connect(self.ws_url) as ws:
                    self.ws = ws
                    print("[OneBot] 连接成功")
                    async for raw_msg in ws:
                        # 单条消息的任何错误（JSON 解析、插件异常、AI 接口超时、发送失败……）
                        # 只记日志并跳过这一条，不能冒泡到外层——否则会断开连接并等 30 秒重连
                        try:
                            data = json.loads(raw_msg)
                            event = self._build_event(data)
                            if event:
                                await self._emit_event(event)
                        except asyncio.CancelledError:
                            raise
                        except websockets.ConnectionClosed:
                            raise
                        except Exception as e:
                            logger.error("[OneBot] 处理消息出错，已跳过该消息: %s\n%s",
                                         e, traceback.format_exc())
                            print(f"[OneBot] 处理消息出错，已跳过该消息: {e}")
                print("[OneBot] 连接已关闭，5 秒后重连...")
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                raise
            except ConnectionRefusedError:
                print("[OneBot] 连接失败：NapCat 未运行，30秒后重试...")
                await asyncio.sleep(30)
            except websockets.ConnectionClosed as e:
                print(f"[OneBot] 连接断开: {e}，5 秒后重连...")
                await asyncio.sleep(5)
            except Exception as e:
                print(f"[OneBot] 连接错误: {e}，30秒后重试...")
                await asyncio.sleep(30)

    def _build_event(self, data: dict) -> Optional[BaseEvent]:
        if data.get("self_id"):
            self.self_id = str(data["self_id"])
        if data.get("post_type") != "message":
            return None

        msg_type = data.get("message_type")
        sender = data.get("sender", {})
        user_id = str(sender.get("user_id", ""))
        user_name = sender.get("nickname", "")
        raw_msg = data.get("raw_message", "")
        msg_id = str(data.get("message_id", ""))

        if msg_type == "private":
            return PrivateMessageEvent(
                type=EventType.MESSAGE_PRIVATE,
                platform=self.platform_name,
                user_id=user_id,
                user_name=user_name,
                message=raw_msg,
                message_id=msg_id,
                adapter=self
            )
        elif msg_type == "group":
            group_id = str(data.get("group_id", ""))
            # 旧写法 "[CQ:at,qq=" in raw_msg 会把 @任何成员 都当成 @机器人。
            # 现在只认 @ 的 QQ 号等于机器人自己（self_id）的情况，并把这段 @ 从文本里去掉再交给插件/AI
            bot_id = str(data.get("self_id") or self.self_id or "")
            at_bot = False

            def _strip_at_bot(m):
                nonlocal at_bot
                if bot_id and m.group(1).strip() == bot_id:
                    at_bot = True
                    return ""
                return m.group(0)
            raw_msg = AT_CQ_RE.sub(_strip_at_bot, raw_msg).strip()
            return GroupMessageEvent(
                type=EventType.MESSAGE_GROUP,
                platform=self.platform_name,
                user_id=user_id,
                user_name=user_name,
                message=raw_msg,
                message_id=msg_id,
                group_id=group_id,
                at_bot=at_bot,
                adapter=self
            )
        return None

    async def send_message(self, target: str, message: str):
        if target.startswith("private_"):
            user_id = int(target.split("_", 1)[1])
            payload = {
                "action": "send_private_msg",
                "params": {"user_id": user_id, "message": message}
            }
        elif target.startswith("group_"):
            group_id = int(target.split("_", 1)[1])
            payload = {
                "action": "send_group_msg",
                "params": {"group_id": group_id, "message": message}
            }
        else:
            print(f"[OneBot] 未知 target: {target}")
            return
        if self.ws:
            await self.ws.send(json.dumps(payload))

    async def stop(self):
        if self.ws:
            await self.ws.close()