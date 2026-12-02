import asyncio
import copy
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from core.workflow import WorkManager, Workspace, schema


def answer(content="", calls=None):
    return {"content": content, "tool_calls": calls or [], "tokens": 2}


def call(name, args, identifier="call_1"):
    return {"id": identifier, "type": "function", "function": {
        "name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


PLAN = answer(json.dumps({"steps": ["执行任务", "核对结果"], "criteria": "文件可读且结果符合目标"}))
REVIEW = answer(json.dumps({"passed": True, "summary": "已核对任务结果；未执行生成的程序。"}))


class Backend:
    client = True
    model = "offline-test"

    def __init__(self, replies):
        self.replies = list(replies)
        self.messages = []

    async def complete(self, messages, tools=None):
        self.messages.append(copy.deepcopy(messages))
        if not self.replies:
            await asyncio.sleep(60)
        return self.replies.pop(0)


class WorkspaceTests(unittest.TestCase):
    def test_paths_cannot_escape_task_directory(self):
        with TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory) / "files")
            for name in ("../private", "/outside", "C:/outside", "a\\b", "file:stream"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    workspace.write(name, "blocked")
            self.assertFalse((Path(directory) / "private").exists())

    def test_write_read_and_syntax_check_are_real(self):
        with TemporaryDirectory() as directory:
            workspace = Workspace(directory)
            result = workspace.write("nested/info.json", '{"answer":42}')
            self.assertEqual(workspace.read("nested/info.json")["content"], '{"answer":42}')
            self.assertEqual(workspace.check("nested/info.json")["sha256"], result["sha256"])
            workspace.write("nested/info.json", "invalid JSON")
            self.assertFalse(workspace.check("nested/info.json")["ok"])
            workspace.write("bad.py", "def invalid(")
            self.assertFalse(workspace.check("bad.py")["ok"])

    def test_file_and_workspace_size_are_bounded(self):
        with TemporaryDirectory() as directory:
            workspace = Workspace(directory)
            with self.assertRaises(ValueError):
                workspace.write("large.txt", "a" * 100001)
            workspace.write("small.txt", "hello")
            self.assertEqual(workspace.listing()["files"], ["small.txt"])


class HarnessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.manager = WorkManager(self.directory.name)

    async def asyncTearDown(self):
        await self.manager.shutdown()
        self.directory.cleanup()

    async def run_task(self, backend, **kwargs):
        task = self.manager.start("创建文件并核对结果", backend, "work", **kwargs)
        await self.manager.running[task["id"]]
        return task

    async def test_work_mode_is_mandatory(self):
        with self.assertRaises(ValueError):
            self.manager.start("hello", Backend([]), "chat")
        self.assertEqual(self.manager.listing(), [])

    async def test_file_generation_tool_protocol_and_independent_verification(self):
        backend = Backend([PLAN, answer(calls=[call("workspace_write", {"path": "plan.md", "content": "# 学习计划"})]),
                           answer("已生成学习计划。"), REVIEW])
        task = await self.run_task(backend)
        self.assertEqual(task["status"], "completed")
        self.assertTrue(task["artifacts"][0]["verified"])
        self.assertEqual(task["tool_calls"], 1)
        transcript = backend.messages[2]
        self.assertEqual([message["role"] for message in transcript], ["system", "user", "assistant", "tool"])
        self.assertEqual(transcript[-1]["tool_call_id"], "call_1")
        self.assertTrue(json.loads(transcript[-1]["content"])["ok"])
        self.assertEqual((Path(self.directory.name) / task["id"] / "files/plan.md").read_text(encoding="utf-8"), "# 学习计划")

    async def test_invalid_file_cannot_be_reported_as_verified(self):
        task = await self.run_task(Backend([PLAN, answer(calls=[call("workspace_write", {"path": "bad.json", "content": "invalid"})]),
                                           answer("文件已写入"), REVIEW]))
        self.assertEqual(task["status"], "needs_attention")
        self.assertFalse(task["verification"]["passed"])

    async def test_missing_promised_file_cannot_pass_verification(self):
        plan = answer(json.dumps({"steps": ["保存文件"], "criteria": "有产物", "files": ["missing.md"]}))
        task = await self.run_task(Backend([plan, answer("文件已生成"), REVIEW]))
        self.assertEqual(task["status"], "needs_attention")
        self.assertFalse(task["verification"]["passed"])

    async def test_unsupported_tool_is_not_executed(self):
        task = await self.run_task(Backend([PLAN, answer(calls=[call("run_shell", {"command": "whoami"})]),
                                           answer("完成"), REVIEW]))
        self.assertEqual(task["status"], "needs_attention")
        self.assertFalse(task["verification"]["passed"])

    async def test_registered_async_tools_are_awaited(self):
        executed = []
        async def probe(value):
            await asyncio.sleep(0)
            executed.append(value)
            return {"ok": True, "value": value}
        def factory(workspace):
            return [schema("async_probe", "test", {"value": {"type": "integer"}}, ["value"])], {"async_probe": probe}
        task = await self.run_task(Backend([PLAN, answer(calls=[call("async_probe", {"value": 42})]), answer("42"), REVIEW]), tool_factory=factory)
        self.assertEqual(executed, [42])
        self.assertEqual(task["status"], "completed")

    async def test_simulated_weather_cannot_be_claimed_as_verified(self):
        with patch("core.tools.WEATHER_API_KEY", None):
            task = await self.run_task(Backend([PLAN, answer(calls=[call("get_weather", {"city": "测试城市"})]),
                                               answer("天气报告"), REVIEW]))
        self.assertEqual(task["status"], "needs_attention")

    async def test_cancel_stops_model_loop_and_keeps_trace(self):
        task = self.manager.start("等待执行", Backend([]), "work")
        await asyncio.sleep(0)
        await self.manager.cancel(task["id"])
        self.assertEqual(task["status"], "cancelled")
        self.assertEqual(task["events"][-1]["kind"], "cancelled")
        self.assertNotIn(task["id"], self.manager.running)

    async def test_timeout_and_round_limit_produce_attention_state(self):
        self.manager.max_seconds = .01
        task = await self.run_task(Backend([]))
        self.assertEqual(task["status"], "needs_attention")
        self.manager.max_seconds = 5
        self.manager.max_rounds = 1
        task = await self.run_task(Backend([PLAN, answer(calls=[call("workspace_list", {})])]))
        self.assertEqual(task["status"], "needs_attention")

    async def test_concurrency_limit_and_interrupted_restart(self):
        self.manager.max_active = 1
        task = self.manager.start("任务一", Backend([]), "work")
        with self.assertRaises(RuntimeError):
            self.manager.start("任务二", Backend([]), "work")
        await self.manager.cancel(task["id"])
        task["status"] = "running"
        self.manager._save(task)
        reloaded = WorkManager(self.directory.name)
        self.assertEqual(reloaded.get(task["id"])["status"], "needs_attention")
        self.assertEqual(reloaded.running, {})

    async def test_context_compaction_preserves_valid_message_protocol(self):
        backend = Backend([PLAN, answer(calls=[call("workspace_write", {"path": "large.md", "content": "a" * 70000})]),
                           answer("已保存文件"), REVIEW])
        task = await self.run_task(backend)
        self.assertEqual(task["status"], "completed")
        self.assertTrue(any(event["kind"] == "context" for event in task["events"]))
        self.assertEqual([message["role"] for message in backend.messages[2]], ["system", "user", "user"])


class WorkAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import httpx
        with patch.dict(os.environ, {"MYBOT_ADMIN_TOKEN": "offline-regression-test-token", "PYGAME_HIDE_SUPPORT_PROMPT": "1"}):
            from core import web_server
        from core.auth import get_admin_token
        self.web = web_server
        self.real_get_work_backend = self.web.get_work_backend
        self.directory = TemporaryDirectory()
        self.manager = WorkManager(self.directory.name)
        self.backend = Backend([PLAN, answer(calls=[call("workspace_write", {"path": "result.txt", "content": "done"})]), answer("done"), REVIEW])
        self.patches = [patch.object(self.web, "_work_manager", self.manager),
                        patch.object(self.web, "get_work_backend", return_value=self.backend),
                        patch.object(self.web, "load_config", return_value={"work_mode": {"enabled": True}})]
        for item in self.patches:
            item.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.web.app), base_url="http://testserver",
                                        headers={"X-MyBot-Token": get_admin_token()})

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.manager.shutdown()
        for item in reversed(self.patches):
            item.stop()
        self.directory.cleanup()

    async def test_auth_mode_gate_and_artifact_download(self):
        response = await self.client.get("/api/work/tasks", headers={"X-MyBot-Token": "invalid"})
        self.assertEqual(response.status_code, 401)
        response = await self.client.post("/api/work/tasks", json={"mode": "chat", "goal": "hello"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.manager.listing(), [])
        response = await self.client.post("/api/work/tasks", json={"mode": "work", "goal": "生成文件"})
        self.assertEqual(response.status_code, 202)
        task_id = response.json()["id"]
        await self.manager.running[task_id]
        response = await self.client.get(f"/api/work/tasks/{task_id}/artifacts/result.txt")
        self.assertEqual(response.text, "done")
        self.assertIn("attachment", response.headers["content-disposition"])
        response = await self.client.get(f"/api/work/tasks/{task_id}/artifacts/task.json")
        self.assertEqual(response.status_code, 404)
        (Path(self.directory.name) / task_id / "files/result.txt").write_text("changed", encoding="utf-8")
        response = await self.client.get(f"/api/work/tasks/{task_id}/artifacts/result.txt")
        self.assertEqual(response.status_code, 409)

    async def test_missing_model_and_disabled_mode_do_not_start_tasks(self):
        with patch.object(self.web, "get_work_backend", return_value=None):
            response = await self.client.post("/api/work/tasks", json={"mode": "work", "goal": "hello"})
            self.assertEqual(response.status_code, 503)
        with patch.object(self.web, "load_config", return_value={"work_mode": {"enabled": False}}):
            response = await self.client.post("/api/work/tasks", json={"mode": "work", "goal": "hello"})
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.manager.listing(), [])

    async def test_regular_chat_never_starts_the_work_harness(self):
        agent = SimpleNamespace(process_message=AsyncMock(return_value="普通聊天回复"))
        with patch.dict(sys.modules, {"plugins.agent_plugin": SimpleNamespace(agent=agent)}):
            with patch.object(self.web, "get_work_manager") as harness:
                response = await self.client.post("/api/chat", json={"message": "帮我做个计划", "mode": "work"})
                self.assertEqual(response.json()["reply"], "普通聊天回复")
                harness.assert_not_called()

    async def test_work_mode_uses_sub_ai_for_all_phases(self):
        main = Backend([])
        main.model = "chat-model"
        sub = Backend([PLAN, answer(calls=[call("workspace_write", {"path": "result.txt", "content": "sub worker"})]),
                       answer("子 AI 完成任务"), REVIEW])
        sub.model = "sub-work-model"
        agent = SimpleNamespace(main_ai=main, sub_ai=sub, reload=Mock())
        with patch.dict(sys.modules, {"plugins.agent_plugin": SimpleNamespace(agent=agent)}):
            with patch.object(self.web, "get_work_backend", self.real_get_work_backend):
                listing = (await self.client.get("/api/work/tasks")).json()
                self.assertEqual(listing["executor"], {"role": "sub_ai", "model": "sub-work-model"})
                response = await self.client.post("/api/work/tasks", json={"mode": "work", "goal": "执行任务"})
                self.assertEqual(response.status_code, 202)
                task = self.manager.get(response.json()["id"])
                await self.manager.running[task["id"]]
        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["executor"], {"role": "sub_ai", "model": "sub-work-model"})
        self.assertEqual(len(sub.messages), 4)
        self.assertEqual(main.messages, [])
        agent.reload.assert_called_once_with()

    async def test_missing_sub_ai_never_falls_back_to_configured_main_ai(self):
        main = Backend([])
        agent = SimpleNamespace(main_ai=main, sub_ai=None, reload=Mock())
        with patch.dict(sys.modules, {"plugins.agent_plugin": SimpleNamespace(agent=agent)}):
            with patch.object(self.web, "get_work_backend", self.real_get_work_backend):
                listing = (await self.client.get("/api/work/tasks")).json()
                self.assertFalse(listing["configured"])
                response = await self.client.post("/api/work/tasks", json={"mode": "work", "goal": "执行任务"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("子 AI", response.json()["error"])
        self.assertEqual(main.messages, [])
        self.assertEqual(self.manager.listing(), [])


class BackendContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_preserves_tool_messages_without_chat_history(self):
        from core.ai_backend import AIBackend
        backend = AIBackend(model="offline")
        backend.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=[]))],
            usage=SimpleNamespace(total_tokens=3))))))
        messages = [{"role": "system", "content": "work"}, {"role": "user", "content": "task"}]
        await backend.complete(messages)
        self.assertEqual(backend.conversation_history, [])
        self.assertEqual(backend.client.chat.completions.create.call_args.kwargs["messages"], messages)

    async def test_work_backend_uses_its_own_persona_without_mutating_context(self):
        from core.ai_backend import AIBackend
        backend = AIBackend(model="sub-work-model", system_prompt="你是负责工作的子 AI 管家")
        create = AsyncMock(return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=[]))],
            usage=SimpleNamespace(total_tokens=3)))
        backend.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        messages = [{"role": "system", "content": "遵守工作协议"}, {"role": "user", "content": "task"}]
        original = copy.deepcopy(messages)
        await backend.complete(messages)
        await backend.complete(messages)
        sent = create.call_args.kwargs
        self.assertEqual(sent["model"], "sub-work-model")
        self.assertIn("负责工作的子 AI 管家", sent["messages"][0]["content"])
        self.assertIn("遵守工作协议", sent["messages"][0]["content"])
        self.assertEqual(sent["messages"][0]["content"].count("负责工作的子 AI 管家"), 1)
        self.assertEqual(messages, original)
        self.assertEqual(backend.conversation_history, [])


if __name__ == "__main__":
    unittest.main()
