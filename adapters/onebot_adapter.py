import json
import asyncio
import re
import websockets
from typing import Optional
from core.adapter import Adapter
from core.event import (
    BaseEvent, EventType,
    PrivateMessageEvent, GroupMessageEvent
)


class OneBotAdapter(Adapter):
    def __init__(self, ws_url: str = "ws://127.0.0.1:6700"):
        super().__init__(platform_name="onebot")
        self.ws_url = ws_url
        self.ws = None

    async def start(self):
        print(f"[OneBot] 连接 {self.ws_url} ...")
        while True:
            try:
                async with websockets.connect(self.ws_url) as ws:
                    self.ws = ws
                    print("[OneBot] 连接成功")
                    async for raw_msg in ws:
                        data = json.loads(raw_msg)
                        event = self._build_event(data)
                        if event:
                            await self._emit_event(event)
            except ConnectionRefusedError:
                print("[OneBot] 连接失败：NapCat 未运行，30秒后重试...")
                await asyncio.sleep(30)
            except Exception as e:
                print(f"[OneBot] 未知错误: {e}，30秒后重试...")
                await asyncio.sleep(30)

    def _build_event(self, data: dict) -> Optional[BaseEvent]:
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
            at_bot = self._is_at_bot(data, raw_msg)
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

    @staticmethod
    def _is_at_bot(data: dict, raw_message: str) -> bool:
        self_id = str(data.get("self_id") or "")
        if not self_id:
            return False
        segments = data.get("message")
        if isinstance(segments, list):
            return any(
                isinstance(segment, dict)
                and segment.get("type") == "at"
                and isinstance(segment.get("data"), dict)
                and str(segment["data"].get("qq", "")) == self_id
                for segment in segments
            )
        # 兼容字符串消息；完整匹配 QQ 号，避免把 @其他人或 @全体当作 @机器人。
        return bool(re.search(
            rf"\[CQ:at,qq={re.escape(self_id)}(?:,[^\]]*)?\]", raw_message
        ))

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
