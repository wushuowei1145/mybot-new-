"""离线回归测试：python -m unittest discover -s tests -v"""
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import yaml

from adapters.onebot_adapter import OneBotAdapter
from core.bootstrap import ensure_config

# 导入 Web 模块时使用测试令牌，避免生成用户的本地密钥文件。
with patch.dict(os.environ, {
    "MYBOT_ADMIN_TOKEN": "offline-regression-test-token",
    "PYGAME_HIDE_SUPPORT_PROMPT": "1",
}):
    from core.agent_manager import AgentManager


class BootstrapTests(unittest.TestCase):
    def test_first_run_creates_valid_config_with_optional_services_disabled(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config" / "agents.yaml"
            self.assertTrue(ensure_config(path))
            config = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertEqual(config["llm_api_key"], "")
            self.assertEqual(config["web"]["host"], "127.0.0.1")
            self.assertEqual(config["adapters"]["onebot_ws_url"], "")
            for service in ("minecraft", "tts", "stt", "vmc", "avatar"):
                self.assertFalse(config[service]["enabled"])

    def test_existing_config_is_preserved_byte_for_byte(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "agents.yaml"
            content = b'# custom settings\r\nllm_main_model: "my-model"\r\n'
            path.write_bytes(content)
            self.assertFalse(ensure_config(path))
            self.assertEqual(path.read_bytes(), content)

    def test_second_start_does_not_replace_config(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "agents.yaml"
            self.assertTrue(ensure_config(path))
            original = path.read_bytes()
            self.assertFalse(ensure_config(path))
            self.assertEqual(path.read_bytes(), original)


class OneBotMentionTests(unittest.TestCase):
    def setUp(self):
        self.adapter = OneBotAdapter()

    def test_group_mentions_match_only_the_bot_account(self):
        cases = [
            ("structured self integer", [{"type": "at", "data": {"qq": 123}}], "", 123, True),
            ("structured self string", [{"type": "at", "data": {"qq": "123"}}], "", "123", True),
            ("structured other user", [{"type": "at", "data": {"qq": "456"}}], "", 123, False),
            ("structured everyone", [{"type": "at", "data": {"qq": "all"}}], "", 123, False),
            ("structured text", [{"type": "text", "data": {"text": "[CQ:at,qq=123]"}}], "", 123, False),
            ("structured authoritative", [], "[CQ:at,qq=123]", 123, False),
            ("malformed segment", [{"type": "at", "data": None}, None], "", 123, False),
            ("raw self", None, "你好[CQ:at,qq=123]", 123, True),
            ("raw self with extra field", "string format", "[CQ:at,qq=123,name=小喵]", 123, True),
            ("raw other user", None, "[CQ:at,qq=456]", 123, False),
            ("raw account prefix", None, "[CQ:at,qq=1234]", 123, False),
            ("raw everyone", None, "[CQ:at,qq=all]", 123, False),
            ("raw escaped", None, "&#91;CQ:at,qq=123&#93;", 123, False),
            ("missing self ID", None, "[CQ:at,qq=123]", None, False),
        ]
        for name, message, raw, self_id, expected in cases:
            with self.subTest(name=name):
                event = self.adapter._build_event({
                    "post_type": "message", "message_type": "group",
                    "self_id": self_id, "sender": {"user_id": 456},
                    "group_id": 789, "message": message, "raw_message": raw,
                })
                self.assertEqual(event.at_bot, expected)

    def test_private_messages_still_build_without_self_id(self):
        event = self.adapter._build_event({
            "post_type": "message", "message_type": "private",
            "sender": {"user_id": 456}, "raw_message": "你好",
        })
        self.assertEqual(event.user_id, "456")
        self.assertEqual(event.message, "你好")


class AvatarIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.original_cwd = Path.cwd()
        os.chdir(self.directory.name)
        # 从没有配置的目录直接构造管理器，也必须能完成首次启动。
        self.agent = AgentManager()
        self.avatar = SimpleNamespace(
            initialize=AsyncMock(), start=AsyncMock(), shutdown=AsyncMock(),
            say_with_gesture=AsyncMock(),
        )

    async def asyncTearDown(self):
        tasks = [self.agent.tts_worker_task, self.agent._anim_task_blink, self.agent.mc_task]
        for task in tasks:
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in tasks if task is not None), return_exceptions=True)
        self.agent.close()
        os.chdir(self.original_cwd)
        self.directory.cleanup()

    def enable_avatar(self):
        path = Path(self.agent.config_path)
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        config["avatar"]["enabled"] = True
        path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        self.agent._load_avatar_config()

    def set_backend(self):
        backend = SimpleNamespace(chat=AsyncMock(return_value={"content": "你好", "tokens": 0}))
        self.agent.main_ai = backend
        self.agent.reload = Mock()
        self.agent._get_main_session = Mock(return_value=backend)
        self.agent._get_sub_session = Mock(return_value=backend)
        return backend

    async def test_disabled_avatar_is_not_created(self):
        self.assertIsNone(self.agent.avatar_config)
        with patch("core.agent_manager.VirtualAvatar") as factory:
            await self.agent._drive_avatar_with_reply("你好")
        factory.assert_not_called()

    async def test_first_reply_initializes_avatar_and_later_replies_reuse_it(self):
        self.enable_avatar()
        with patch("core.agent_manager.VirtualAvatar", return_value=self.avatar) as factory:
            await self.agent._drive_avatar_with_reply("你好")
            await self.agent._drive_avatar_with_reply("再见")
        factory.assert_called_once_with(self.agent.avatar_config)
        self.avatar.initialize.assert_awaited_once()
        self.avatar.start.assert_awaited_once()
        self.assertEqual(self.avatar.say_with_gesture.await_count, 2)

    async def test_concurrent_replies_initialize_only_once(self):
        self.enable_avatar()

        async def initialize():
            await asyncio.sleep(0)

        self.avatar.initialize.side_effect = initialize
        with patch("core.agent_manager.VirtualAvatar", return_value=self.avatar) as factory:
            await asyncio.gather(
                self.agent._drive_avatar_with_reply("第一条"),
                self.agent._drive_avatar_with_reply("第二条"),
            )
        factory.assert_called_once()
        self.avatar.initialize.assert_awaited_once()
        self.avatar.start.assert_awaited_once()
        self.assertEqual(self.avatar.say_with_gesture.await_count, 2)

    async def test_initialization_failure_falls_back_and_can_retry(self):
        self.enable_avatar()
        self.avatar.initialize.side_effect = RuntimeError("offline test failure")
        self.agent.vmc = Mock()
        self.agent._vmc_set_expression = Mock()
        with patch("core.agent_manager.VirtualAvatar", return_value=self.avatar):
            with self.assertLogs("core.agent_manager", level="ERROR"):
                await self.agent._drive_avatar_with_reply("你好")
            self.assertIsNone(self.agent.avatar)
            self.assertFalse(self.agent._avatar_started)
            self.avatar.shutdown.assert_awaited_once()
            self.agent._vmc_set_expression.assert_called_once()
            self.avatar.initialize.side_effect = None
            await self.agent._drive_avatar_with_reply("再试一次")
        self.assertIs(self.agent.avatar, self.avatar)
        self.assertTrue(self.agent._avatar_started)
        self.avatar.say_with_gesture.assert_awaited_once_with("再试一次")

    async def test_normal_message_reaches_avatar_from_initial_none(self):
        self.enable_avatar()
        self.set_backend()
        with patch("core.agent_manager.VirtualAvatar", return_value=self.avatar):
            reply = await self.agent.process_message("你好", user_id="123")
        self.assertEqual(reply, "你好")
        self.avatar.say_with_gesture.assert_awaited_once_with("你好")

    async def test_streaming_message_also_initializes_avatar(self):
        self.enable_avatar()
        backend = self.set_backend()

        async def chat_stream(message):
            yield "你"
            yield "好"

        backend.chat_stream = chat_stream
        with patch("core.agent_manager.VirtualAvatar", return_value=self.avatar):
            reply = "".join([chunk async for chunk in self.agent.process_message_stream("你好", user_id="123")])
        self.assertEqual(reply, "你好")
        self.avatar.say_with_gesture.assert_awaited_once_with("你好")


if __name__ == "__main__":
    unittest.main()
