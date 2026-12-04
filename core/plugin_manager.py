import os
import importlib
import inspect
import json
import asyncio
from typing import Dict, Any, Optional
from .event import BaseEvent


class PluginSession:
    """
    为插件提供用户会话管理，自动清除过期会话
    每个插件实例拥有独立的会话空间
    """
    def __init__(self, timeout: int = 600):
        self._data: Dict[str, Any] = {}
        self._timeout = timeout

    def get(self, user_id: str, key: str, default=None):
        """获取用户会话中的值，如果会话过期则返回默认值"""
        now = asyncio.get_event_loop().time()
        session = self._data.get(user_id)
        if session and (now - session.get('_timestamp', 0) < self._timeout):
            return session.get(key, default)
        else:
            # 过期则清理
            self._data.pop(user_id, None)
        return default

    def set(self, user_id: str, key: str, value):
        """设置用户会话中的值，刷新时间戳"""
        now = asyncio.get_event_loop().time()
        session = self._data.get(user_id, {'_timestamp': now})
        session[key] = value
        session['_timestamp'] = now
        self._data[user_id] = session

    def clear_user(self, user_id: str):
        """清除指定用户的所有会话数据"""
        self._data.pop(user_id, None)

    def get_all(self, user_id: str) -> dict:
        """获取指定用户的所有会话数据"""
        now = asyncio.get_event_loop().time()
        session = self._data.get(user_id)
        if session and (now - session.get('_timestamp', 0) < self._timeout):
            return {k: v for k, v in session.items() if k != '_timestamp'}
        return {}


class PluginStorage:
    """
    简单 JSON 文件存储，保存于 plugins/storage/ 目录下
    每个插件拥有独立的 JSON 文件
    """
    def __init__(self, storage_dir: str, plugin_name: str):
        os.makedirs(storage_dir, exist_ok=True)
        self.filepath = os.path.join(storage_dir, f"{plugin_name}.json")
        self._data = {}
        if os.path.exists(self.filepath):
            try:
                with open(self.filepath, 'r', encoding='utf-8') as f:
                    self._data = json.load(f)
            except:
                self._data = {}

    def get(self, key: str, default=None):
        """获取存储值"""
        return self._data.get(key, default)

    def set(self, key: str, value):
        """设置存储值并立即保存"""
        self._data[key] = value
        self.save()

    def delete(self, key: str):
        """删除存储键"""
        if key in self._data:
            del self._data[key]
            self.save()

    def save(self):
        """保存到文件"""
        with open(self.filepath, 'w', encoding='utf-8') as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)

    def get_all(self) -> dict:
        """获取全部存储数据"""
        return self._data.copy()


class Plugin:
    """
    插件实例类
    每个加载的插件对应一个 Plugin 实例
    """
    def __init__(self, name: str, module, manager: 'PluginManager'):
        self.name = name
        self.module = module
        self.manager = manager
        self.commands: dict = getattr(module, "__commands__", {})
        self.has_event_handler = hasattr(module, "handle_event")

        # 会话支持（每个插件独立）
        self.session = PluginSession()

        # 存储支持
        self.storage = None
        storage_name = getattr(module, "__storage_name__", None)
        if storage_name:
            storage_dir = os.path.join(manager.base_path, "..", "plugins", "storage")
            self.storage = PluginStorage(storage_dir, storage_name)

        # 配置支持
        self.config = {}
        self.config_schema = getattr(module, "__config_schema__", None)
        self.default_config = getattr(module, "__default_config__", {})
        self.config_path = os.path.join(manager.base_path, "..", "plugins", "configs", f"{name}.json")
        self._load_config()

        # 定时任务支持
        self.schedule_task = None
        if hasattr(module, "schedule") and callable(module.schedule):
            self.schedule_task = asyncio.create_task(self._run_schedule(module.schedule))

    def _load_config(self):
        """加载插件配置"""
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, 'r', encoding='utf-8') as f:
                    self.config = json.load(f)
            except:
                self.config = self.default_config
        else:
            self.config = self.default_config

    def save_config(self, new_config: dict):
        """保存插件配置"""
        self.config = new_config
        os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
        with open(self.config_path, 'w', encoding='utf-8') as f:
            json.dump(self.config, f, ensure_ascii=False, indent=2)

    async def handle_event(self, event: BaseEvent):
        """
        处理事件
        优先调用 handle_event，否则检查命令匹配
        """
        # 注入插件实例引用到模块，方便插件内使用 self
        if hasattr(self.module, 'plugin_instance'):
            self.module.plugin_instance = self

        # 1. 如果有事件处理器，调用它
        if self.has_event_handler:
            handler = getattr(self.module, "handle_event")
            sig = inspect.signature(handler)
            params = list(sig.parameters.keys())
            if len(params) >= 2:
                await handler(event, self)
            else:
                await handler(event)
            return

        # 2. 检查命令匹配（仅对消息事件）
        if not event.type.value.startswith("message"):
            return

        text = event.message if hasattr(event, "message") else ""
        for prefix, handler in self.commands.items():
            if text.startswith(prefix):
                args = text[len(prefix):].strip()
                sig = inspect.signature(handler)
                params = list(sig.parameters.keys())
                if len(params) >= 3:
                    await handler(event, args, self)
                else:
                    await handler(event, args)
                return

    async def _run_schedule(self, func):
        """
        运行定时任务
        插件在模块中定义 async def schedule(plugin): 即可
        """
        try:
            await func(self)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[插件 {self.name}] 定时任务错误: {e}")

    async def stop(self):
        """停止插件（取消定时任务）"""
        if self.schedule_task:
            self.schedule_task.cancel()
            self.schedule_task = None


class PluginManager:
    """
    插件管理器
    负责扫描、加载、管理所有插件
    """
    def __init__(self, plugin_folder: str = "plugins"):
        self.plugin_folder = plugin_folder
        self.plugins: Dict[str, Plugin] = {}
        self.base_path = os.path.join(os.path.dirname(__file__), "..", self.plugin_folder)
        self.base_path = os.path.abspath(self.base_path)

    def load_all(self):
        """
        加载所有插件
        从 plugins/ 目录扫描所有 .py 文件（排除 __init__.py 和以 _ 开头的）
        """
        if not os.path.exists(self.base_path):
            os.makedirs(self.base_path)

        for filename in os.listdir(self.base_path):
            if filename.endswith(".py") and not filename.startswith("_") and filename != "__init__.py":
                name = filename[:-3]
                try:
                    mod = importlib.import_module(f"{self.plugin_folder}.{name}")
                    self.plugins[name] = Plugin(name, mod, self)
                    print(f"[插件] 已加载: {name}")
                except Exception as e:
                    print(f"[插件] 加载失败 {name}: {e}")

    def load_plugin(self, name: str) -> bool:
        """
        动态加载单个插件
        """
        try:
            mod = importlib.import_module(f"{self.plugin_folder}.{name}")
            self.plugins[name] = Plugin(name, mod, self)
            print(f"[插件] 已加载: {name}")
            return True
        except Exception as e:
            print(f"[插件] 加载失败 {name}: {e}")
            return False

    def reload_plugin(self, name: str) -> bool:
        """
        重新加载单个插件
        """
        if name in self.plugins:
            # 先停止旧插件
            asyncio.create_task(self.plugins[name].stop())
            del self.plugins[name]

        # 重新导入模块
        try:
            import importlib
            if f"{self.plugin_folder}.{name}" in importlib.sys.modules:
                importlib.reload(importlib.import_module(f"{self.plugin_folder}.{name}"))
            mod = importlib.import_module(f"{self.plugin_folder}.{name}")
            self.plugins[name] = Plugin(name, mod, self)
            print(f"[插件] 已重载: {name}")
            return True
        except Exception as e:
            print(f"[插件] 重载失败 {name}: {e}")
            return False

    def unload_plugin(self, name: str) -> bool:
        """
        卸载单个插件
        """
        if name in self.plugins:
            asyncio.create_task(self.plugins[name].stop())
            del self.plugins[name]
            print(f"[插件] 已卸载: {name}")
            return True
        return False

    def get_plugin(self, name: str) -> Optional[Plugin]:
        """获取插件实例"""
        return self.plugins.get(name)

    def get_all_plugins(self) -> Dict[str, Plugin]:
        """获取所有插件实例"""
        return self.plugins

    async def _dispatch_command(self, event: BaseEvent) -> bool:
        """
        先在所有插件的 __commands__ 里找命令（例如 /ban）。
        命中后执行命令并取消事件，后面的插件（包括 AI 对话插件）不会再处理这条消息。
        返回是否命中。
        """
        text = (getattr(event, "message", "") or "").strip()
        if not text:
            return False
        # 前缀越长越优先，避免 /ban 抢先匹配 /banlist 之类的命令
        candidates = []
        for plugin in self.plugins.values():
            for prefix, handler in (plugin.commands or {}).items():
                candidates.append((prefix, plugin, handler))
        candidates.sort(key=lambda c: len(c[0]), reverse=True)
        for prefix, plugin, handler in candidates:
            if not prefix or not text.startswith(prefix):
                continue
            rest = text[len(prefix):]
            if rest and rest[0].isascii() and rest[0].isalpha():
                continue   # “/bananas” 不应当被当成 “/ban”；“/ban123” 仍然有效
            args = rest.strip()
            try:
                params = list(inspect.signature(handler).parameters.keys())
                if len(params) >= 3:
                    await handler(event, args, plugin)
                else:
                    await handler(event, args)
            except Exception as e:
                print(f"[插件 {plugin.name}] 命令 {prefix} 执行出错: {e}")
            event.cancel()
            return True
        return False

    async def process_event(self, event: BaseEvent):
        """
        将事件分发给所有插件处理。
        - 消息事件先匹配命令，命中就只执行命令，不再交给 AI 回复；
        - 每个插件单独捕获异常：一个插件出错只记日志，不影响其他插件，也不会让适配器断线；
        - 事件被取消（cancelled）后停止分发。
        """
        if event.type.value.startswith("message"):
            if await self._dispatch_command(event):
                return
        for plugin in list(self.plugins.values()):
            if event.is_cancelled():
                break
            try:
                await plugin.handle_event(event)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                import traceback
                print(f"[插件 {plugin.name}] 处理事件出错，已跳过: {e}")
                traceback.print_exc()

    def get_plugin_info(self, name: str) -> Optional[dict]:
        """获取插件信息"""
        plugin = self.plugins.get(name)
        if not plugin:
            return None
        return {
            "name": plugin.name,
            "has_event_handler": plugin.has_event_handler,
            "commands": list(plugin.commands.keys()),
            "has_schedule": plugin.schedule_task is not None,
            "config": plugin.config,
            "config_schema": plugin.config_schema,
        }

    def list_plugins(self) -> list:
        """列出所有插件信息"""
        return [self.get_plugin_info(name) for name in self.plugins]