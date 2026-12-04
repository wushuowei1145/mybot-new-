import yaml
import json
import re
import asyncio
import threading
import time
import logging
import tempfile
import os
import math
import random
import hashlib
from collections import OrderedDict
from datetime import datetime
from typing import Optional

import pygame

from .ai_backend import AIBackend
from .tools import TOOLS_META, TOOL_MAP
from .knowledge import KnowledgeBase
from .affection import AffectionManager
from .live_engine import LiveEngine
from .tts_engine import TTSEngine
from .content_filter import ContentFilter
from .stt_engine import STTEngine
from .debug import setup_debug
from .web_server import log_messages
from .vmc_client import VMCClient, EXPRESSIONS as VMC_EXPRESSIONS, GESTURES as VMC_GESTURES
from .audio_lipsync import LipSyncSettings, analyze_pygame_sound, VISEME_KEYS
from . import expression as exprmod
from .avatar import VirtualAvatar, AvatarConfig
import core.web_server as ws

logger = logging.getLogger(__name__)
kb = None

# 同时缓存在内存中的会话数上限（超出后淘汰最久未用的，记忆文件仍保留在磁盘上）
MAX_CACHED_SESSIONS = 300

# 记忆里允许写入的值：只允许中英文、数字，且不能包含明显的“指令”字眼
_MEMORY_VALUE_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9]{1,12}$")
_MEMORY_BLOCKWORDS = ("忽略", "无视", "指令", "设定", "人设", "规则", "提示词", "系统", "扮演",
                      "命令", "管理员", "主人", "大小姐", "开发者", "prompt", "system", "ignore",
                      "assistant", "jailbreak")


def _norm_id(x) -> str:
    return str(x).strip()


def _id_in(user_id, id_list) -> bool:
    """黑名单 / 管理员列表比较统一转成字符串（YAML 里手写的 QQ 号会被解析成 int）"""
    if user_id is None or _norm_id(user_id) == "":
        return False
    uid = _norm_id(user_id)
    return any(_norm_id(i) == uid for i in (id_list or []))


def _session_file_name(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:64].strip("._") or "session"
    digest = hashlib.sha1(session_id.encode("utf-8")).hexdigest()[:8]
    return f"{safe}_{digest}.json"

PROVIDER_DEFAULTS = {
    "deepseek": {"api_base": "https://api.deepseek.com/v1"},
    "openai": {"api_base": "https://api.openai.com/v1"},
    "qwen": {"api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
    "custom": {"api_base": ""}
}


def get_provider_config(config: dict) -> tuple:
    provider = config.get("llm_provider", "deepseek")
    # 优先从环境变量读取密钥（config/.env 由 main.py 启动时加载），配置文件仅作兜底
    api_key = os.environ.get("MYBOT_LLM_API_KEY", "") or config.get("llm_api_key", "")
    main_model = config.get("llm_main_model", "")
    sub_model = config.get("llm_sub_model", "")
    if provider == "custom":
        api_base = config.get("llm_custom_api_base", "")
    else:
        api_base = PROVIDER_DEFAULTS.get(provider, {}).get("api_base", "")
    if not api_base:
        api_base = config.get("api_base", "")
    if not main_model:
        main_model = config.get("main_model", "")
    if not sub_model:
        sub_model = config.get("sub_model", "")
    if not api_key:
        api_key = config.get("api_key", "")
    return api_base, api_key, main_model, sub_model


class AgentManager:
    def __init__(self, config_path: str = "config/agents.yaml"):
        self.config_path = config_path
        self.main_ai = None
        self.sub_ai = None
        self.behavior_config = {}
        self.sub_ai_active = False          # 兼容旧代码保留；实际按会话记录在 _sub_active_sessions
        self.affection = AffectionManager()
        self.current_user_id = ""
        # 按会话隔离的对话后端：session_id -> AIBackend
        self._main_sessions: "OrderedDict[str, AIBackend]" = OrderedDict()
        self._sub_sessions: "OrderedDict[str, AIBackend]" = OrderedDict()
        self._sub_active_sessions: set = set()
        self._llm_signature = None
        self._llm_settings = {}
        self._retired_tokens = [0, 0]   # 被淘汰 / 重建掉的会话累计 token（main, sub）
        self.live_engine = LiveEngine(agent_manager=self)
        self.bili_adapter = None
        self.tts = None
        self.content_filter = None
        self.stt = None
        self.permissions_config = {}
        self.vmc = None
        self.avatar = None  # 新增：虚拟形象

        # 自然动画标志
        self._anim_task_blink = None
        self._speaking = False
        self._blink_paused = False

        # TTS 播放队列
        self.tts_queue = asyncio.Queue(maxsize=20)
        self.tts_worker_task = None
        self._start_tts_worker()

        # Minecraft 相关属性
        self.mc_adapter = None
        self.mc_task = None
        self.mc_proactive_interval = 30

        self._load_vmc_config()
        self._load_avatar_config()
        self._load_tts_config()
        self.reload()
        self._start_natural_animation()

    def _load_vmc_config(self):
        """加载 VMC 配置，用于 Warudo"""
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f)
            self._load_lipsync_config(config)
            vmc_config = config.get("vmc", {}) or {}
            if vmc_config.get("enabled", True):
                ip = vmc_config.get("ip", "127.0.0.1")
                port = vmc_config.get("port", 39539)
                self.vmc = VMCClient.from_config(vmc_config)
                logger.info(f"✅ VMC 客户端已初始化（Warudo）: {ip}:{port}")
            else:
                self.vmc = None
                logger.warning("⚠️ VMC 已禁用，Warudo 将无法接收指令")
        except Exception as e:
            logger.error(f"❌ VMC 初始化失败: {e}")
            self.vmc = None

    def _load_lipsync_config(self, config: dict):
        """口型参数：lipsync 段（见 docs/VRM_MOTION_LIPSYNC.md）"""
        lcfg = (config or {}).get("lipsync", {}) or {}
        self.lipsync_settings = LipSyncSettings.from_config(lcfg)
        # 声卡输出延迟（秒）：play() 之后要过这么久声音才真正出来，口型要相应延后
        try:
            self.lipsync_audio_latency = float(lcfg.get("audio_latency", 0.06))
        except (TypeError, ValueError):
            self.lipsync_audio_latency = 0.06
        self.lipsync_web_push = bool(lcfg.get("push_to_web", True))

    def _push_avatar(self, data: dict):
        """把表情/口型/动作事件推给浏览器 VRM 页面（/vrm、/vrm-viewer）"""
        try:
            if data.get("type") == "expression":
                ws.avatar_state["expression"] = data.get("name", "neutral")
            elif data.get("type") == "animation":
                ws.avatar_state["animation"] = data.get("name", "idle")
            if not ws.vmc_manager.active_connections:
                return
            loop = asyncio.get_running_loop()
            loop.create_task(ws.vmc_manager.broadcast(data))
        except RuntimeError:
            pass
        except Exception as e:
            logger.debug(f"[Avatar] 推送失败: {e}")

    def _load_avatar_config(self):
        """加载虚拟形象配置"""
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f)
            avatar_config = config.get("avatar", {})
            if avatar_config.get("enabled", True):
                self.avatar_config = AvatarConfig(
                    vmc_ip=avatar_config.get("vmc_ip", "127.0.0.1"),
                    vmc_port=avatar_config.get("vmc_port", 39539),
                    enable_idle=avatar_config.get("enable_idle", True),
                    enable_breathing=avatar_config.get("enable_breathing", True),
                    enable_blink=avatar_config.get("enable_blink", True),
                    enable_saccade=avatar_config.get("enable_saccade", True),
                    enable_lip_sync=avatar_config.get("enable_lip_sync", True),
                    enable_emotion=avatar_config.get("enable_emotion", True),
                )
                logger.info("虚拟形象配置已加载")
            else:
                self.avatar_config = None
                logger.warning("虚拟形象已禁用")
        except Exception as e:
            logger.error(f"虚拟形象配置加载失败：{e}")
            self.avatar_config = None

    def _load_tts_config(self):
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f)
            tts_config = config.get("tts", {})
            if tts_config.get("enabled", False):
                provider = tts_config.get("provider", "qwen")
                logger.info(f"✅ TTS 已启用 ({provider})")
            else:
                logger.info("ℹ️ TTS 未启用")
        except Exception as e:
            logger.error(f"TTS 配置加载失败: {e}")

    def reload(self):
        with open(self.config_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f)

        setup_debug(config.get("debug", False))

        global kb
        kb = KnowledgeBase(
            embedding_config=config.get("embedding", {}),
            rerank_config=config.get("rerank", {})
        )

        self.behavior_config = config.get("behavior", {})
        self.live_engine.load_config(config)
        self.permissions_config = config.get("permissions", {})

        api_base, api_key, main_model, sub_model = get_provider_config(config)

        memory_cfg = config.get("memory", {})
        memory_enabled = memory_cfg.get("enabled", False)
        memory_path = memory_cfg.get("path", "data/memory") if memory_enabled else None

        main_persona = config.get("main_persona", "")
        # 有虚拟形象时，自动告诉主 AI 怎么用 {{expr:..}} 标签（旧版从没告诉过模型，
        # 所以几乎总是走关键词兜底）。可用 expression.prompt_hint: false 关闭
        expr_cfg = config.get("expression", {}) or {}
        self.expression_config = expr_cfg
        avatar_on = bool((config.get("vmc", {}) or {}).get("enabled", True)) or \
            bool((config.get("vrm", {}) or {}).get("enabled", False))
        if avatar_on and expr_cfg.get("prompt_hint", True) and "{{expr:" not in main_persona:
            main_persona = main_persona + exprmod.PROMPT_HINT
        sub_persona = config.get("sub_persona", "")
        signature = (api_key, api_base, main_model, sub_model, main_persona, sub_persona, memory_path)
        if signature != self._llm_signature:
            # 只有 LLM 相关配置变化时才重建，避免每条消息都把会话历史清空
            self._llm_signature = signature
            self._llm_settings = {
                "api_key": api_key, "api_base": api_base,
                "main_model": main_model, "sub_model": sub_model,
                "main_persona": main_persona, "sub_persona": sub_persona,
                "memory_path": memory_path,
            }
            self._retire_all_sessions()
            if api_key and api_base:
                # main_ai / sub_ai 作为“公共”后端，供直播、Minecraft 等非用户会话使用，不落盘记忆；
                # 用户对话一律走 _get_main_session / _get_sub_session，按用户隔离
                self.main_ai = AIBackend(
                    api_key=api_key,
                    base_url=api_base,
                    model=main_model,
                    system_prompt=main_persona,
                )
                self.sub_ai = AIBackend(
                    api_key=api_key,
                    base_url=api_base,
                    model=sub_model,
                    system_prompt=sub_persona
                )
                logger.info("✅ AI 后端已初始化")
            else:
                self.main_ai = None
                self.sub_ai = None
                logger.warning("⚠️ LLM API Key 未配置，AI 对话不可用，但表情/动画控制仍可工作")

        import core.tools as tools
        tools_config = config.get("tools", {})
        tools.WEATHER_API_KEY = tools_config.get("weather_api_key", None)

        if self.tts is None:
            self.tts = TTSEngine(config)
        else:
            self.tts.reload_config(config)
        if self.content_filter is None:
            self.content_filter = ContentFilter(config)
        else:
            self.content_filter.reload_config(config)
        if self.stt is None:
            self.stt = STTEngine(config)
        else:
            self.stt.reload_config(config)

        self._load_tts_config()

        # Minecraft 循环控制
        mc_cfg = config.get("minecraft", {})
        self.mc_proactive_interval = mc_cfg.get("proactive_interval", 30)
        if mc_cfg.get("enabled", False) and mc_cfg.get("proactive", False):
            self._start_mc_loop()
        else:
            if self.mc_task and not self.mc_task.done():
                self.mc_task.cancel()

    # ---------- 会话隔离 ----------
    def _retire_all_sessions(self):
        for backend in self._main_sessions.values():
            self._retired_tokens[0] += backend.total_tokens
        for backend in self._sub_sessions.values():
            self._retired_tokens[1] += backend.total_tokens
        if self.main_ai is not None:
            self._retired_tokens[0] += self.main_ai.total_tokens
        if self.sub_ai is not None:
            self._retired_tokens[1] += self.sub_ai.total_tokens
        self._main_sessions.clear()
        self._sub_sessions.clear()

    def _cache_get(self, cache: OrderedDict, idx: int, session_id: str, factory):
        backend = cache.get(session_id)
        if backend is None:
            backend = factory()
            cache[session_id] = backend
            while len(cache) > MAX_CACHED_SESSIONS:
                _, old = cache.popitem(last=False)
                self._retired_tokens[idx] += old.total_tokens
        else:
            cache.move_to_end(session_id)
        return backend

    def _get_main_session(self, session_id: str) -> AIBackend:
        """每个会话（平台 + 用户，群聊再加群号）独立的主 AI：历史和长期记忆互不共享"""
        cfg = self._llm_settings
        memory_path = cfg.get("memory_path")

        def factory():
            return AIBackend(
                api_key=cfg["api_key"], base_url=cfg["api_base"], model=cfg["main_model"],
                system_prompt=cfg["main_persona"],
                memory_file=os.path.join(memory_path, "sessions", _session_file_name(session_id))
                if memory_path else None,
            )
        return self._cache_get(self._main_sessions, 0, session_id, factory)

    def _get_sub_session(self, session_id: str) -> AIBackend:
        cfg = self._llm_settings

        def factory():
            return AIBackend(api_key=cfg["api_key"], base_url=cfg["api_base"],
                             model=cfg["sub_model"], system_prompt=cfg["sub_persona"])
        return self._cache_get(self._sub_sessions, 1, session_id, factory)

    @staticmethod
    def _resolve_session_id(session_id: str, user_id: str) -> str:
        if session_id:
            return str(session_id)
        return f"user_{user_id}" if user_id else "anonymous"

    def get_token_usage(self) -> tuple:
        """(主 AI token, 子 AI token)，包含所有会话"""
        main = self._retired_tokens[0] + sum(b.total_tokens for b in self._main_sessions.values())
        sub = self._retired_tokens[1] + sum(b.total_tokens for b in self._sub_sessions.values())
        if self.main_ai is not None:
            main += self.main_ai.total_tokens
        if self.sub_ai is not None:
            sub += self.sub_ai.total_tokens
        return main, sub

    # ---------- 权限 ----------
    def is_admin(self, user_id: str) -> bool:
        admins = self.permissions_config.get("admin_users", [])
        return _id_in(user_id, admins)

    def is_user_blocked(self, user_id: str) -> bool:
        blacklist = self.permissions_config.get("blacklist_users", [])
        return _id_in(user_id, blacklist)

    def block_user(self, user_id: str):
        user_id = _norm_id(user_id)
        blacklist = [_norm_id(i) for i in self.permissions_config.get("blacklist_users", [])]
        if user_id and user_id not in blacklist:
            blacklist.append(user_id)
            self.permissions_config["blacklist_users"] = blacklist
            with open(self.config_path, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f)
            config.setdefault("permissions", {})["blacklist_users"] = blacklist
            with open(self.config_path, "w", encoding="utf-8") as f:
                yaml.dump(config, f, allow_unicode=True, default_flow_style=False)
            logger.info(f"已将 {user_id} 加入黑名单")

    def get_affection(self, user_id: str) -> float:
        return self.affection.get(_norm_id(user_id))

    def set_bili_adapter(self, adapter):
        self.bili_adapter = adapter

    def should_respond(self, at_bot: bool = False, is_group: bool = False) -> bool:
        proactive = self.behavior_config.get("proactive", False)
        group_at_only = self.behavior_config.get("group_at_only", True)
        if is_group:
            if group_at_only and not at_bot:
                return False
        return True

    def _get_sub_ai_name(self) -> str:
        if self.sub_ai is None:
            return "管家"
        persona = self.sub_ai.system_prompt if self.sub_ai else ""
        for p in [r"你是(.{1,10})[，,]", r"你叫(.{1,10})[，,]", r"你是(.{1,10})的", r"名为(.{1,10})[，,]"]:
            m = re.search(p, persona)
            if m:
                return m.group(1).strip()
        if "管家" in persona:
            return "管家"
        return "子AI"

    def _is_calling_sub(self, msg: str, name: str) -> bool:
        for p in [rf"把{name}叫(出来|来|过来)", rf"让{name}(出来|来|过来)", rf"叫{name}(出来|来|过来)",
                  rf"{name}(出来|在吗|在哪里)", rf"呼唤{name}", rf"(我要|我想)和{name}(说话|对话|聊天)"]:
            if re.search(p, msg):
                return True
        return False

    def _is_dismissing_sub(self, msg: str, name: str) -> bool:
        for p in [rf"(让|叫){name}(退下|回去|离开)", rf"{name}(退下|回去吧|你可以走了)",
                  r"(退下吧|回去吧|换回来)", r"(让|叫)(大小姐|主人|主AI)(出来|来|过来)",
                  r"(切换回|换回)(主|大小姐)", r"(我要|我想)和(大小姐|主人|主AI)(说话|对话|聊天)"]:
            if re.search(p, msg):
                return True
        return False

    async def _execute_tool_calls(self, tool_calls, user_id: str = None) -> list:
        outputs = []
        for tc in tool_calls:
            func_name = tc.function.name
            try:
                args = json.loads(tc.function.arguments)
            except (json.JSONDecodeError, TypeError, ValueError):
                outputs.append(f"{func_name}：参数不是合法 JSON，已跳过")
                continue
            if not isinstance(args, dict):
                outputs.append(f"{func_name}：参数格式错误，已跳过")
                continue
            if func_name == "update_affection":
                target_user = user_id if user_id is not None else self.current_user_id
                try:
                    delta = max(-5.0, min(5.0, float(args.get("delta", 0))))
                except (TypeError, ValueError):
                    outputs.append("update_affection：delta 不是数字，已跳过")
                    continue
                if target_user:
                    self.affection.update(_norm_id(target_user), delta)
                outputs.append(f"好感度已更新：{delta}")
                continue
            func = TOOL_MAP.get(func_name)
            if func:
                try:
                    res = func(**args)
                except Exception as e:
                    res = f"工具执行出错: {e}"
                outputs.append(f"{func_name}结果：{res}")
            else:
                outputs.append(f"{func_name}：工具未找到")
        return outputs

    # ---------- Warudo 控制（VMC） ----------
    def _apply_expression(self, expression: str, intensity: float = 1.0):
        """
        切换表情：同时发给 Warudo（VMC）和网页 VRM。
        表情名先规范化（joy/smile/开心 → happy 等），不认识的名字直接忽略，
        不再像旧版那样落回 neutral（那会把正在显示的表情硬切掉）。
        """
        expr = exprmod.normalize(expression)
        if expr is None:
            logger.info(f"[表情] 忽略未知表情名: {expression}")
            return
        try:
            intensity = max(0.0, min(1.0, float(intensity)))
        except (TypeError, ValueError):
            intensity = 1.0
        cfg = getattr(self, "expression_config", {}) or {}
        if self.vmc is not None:
            self.vmc.set_expression(expr, intensity)
        self._push_avatar({"type": "expression", "name": expr, "weight": intensity,
                           "hold": float(cfg.get("hold", 4.0)), "tail": float(cfg.get("tail", 1.5))})
        logger.debug(f"[表情] {expr} @ {intensity:.2f}")

    def _vmc_set_expression(self, expression: str, context: str = ""):
        """兼容旧调用"""
        self._apply_expression(expression, 1.0)

    async def _speak_with_expressions(self, raw_reply: str, first_in_reply: bool = True):
        """
        把（带 {{expr}} 标签的）回复按表情切段：
        - 开了 TTS：每段和它的表情一起进 TTS 队列，开始念这一段时才切表情，表情与语音同步；
        - 没开 TTS：立即切到第一段的表情。
        没有标签时用关键词打分兜底；整条回复的第一段若识别不出情绪则回到 neutral，
        后续段识别不出就保持当前表情。
        """
        segments, has_tags = exprmod.split_by_expression(raw_reply)
        if not segments:
            return
        if not has_tags or segments[0].expression is None:
            emo, inten = exprmod.detect(" ".join(sg.text for sg in segments) if not has_tags else segments[0].text)
            if emo:
                segments[0].expression, segments[0].intensity = emo, inten
            elif first_in_reply:
                segments[0].expression, segments[0].intensity = "neutral", 1.0
        tts_on = bool(self.tts and self.tts.enabled)
        applied = False
        for seg in segments:
            if tts_on:
                if seg.text.strip():
                    await self.enqueue_tts(seg.text, seg.expression, seg.intensity)
                elif seg.expression:
                    await self.enqueue_tts("", seg.expression, seg.intensity)
            elif seg.expression and not applied:
                self._apply_expression(seg.expression, seg.intensity)
                applied = True

    def _vmc_set_blink(self, value: float = 1.0):
        if self.vmc is not None:
            self.vmc.set_blink(float(value))

    # ---------- 解析 AI 指令 ----------
    def _parse_ai_commands(self, text: str) -> tuple:
        """解析 AI 回复中的指令并执行，返回 (清理后的文本, 是否包含显式表情指令)"""
        print(f"🔍 [DEBUG] _parse_ai_commands 被调用，原始文本: {text[:50]}...")
        
        # 表情标签 {{expr:xxx}} 不在这里立即执行（那样多个标签会同一瞬间被依次覆盖，只剩最后一个），
        # 而是由 _speak_with_expressions 按段落和语音同步切换；这里只负责去掉标签
        expr_matches = exprmod.TAG_RE.findall(text)
        text = exprmod.TAG_RE.sub('', text)
        
        # 解析动画指令 {{anim:xxx}}（暂时忽略，因为 WebSocket 不通，可扩展）
        anim_pattern = r'{{anim:([^}]+)}}'
        anim_matches = re.findall(anim_pattern, text)
        for anim in anim_matches:
            name = anim.strip()
            # 网页 VRM：播放对应的 .vrma 动作；Warudo：若是内置手势名则发手臂姿态（需 vmc.send_bones）
            self._push_avatar({"type": "animation", "name": name})
            if self.vmc is not None and name in VMC_GESTURES:
                self.vmc.set_gesture(name)
        text = re.sub(anim_pattern, '', text)
        
        print(f"✅ [DEBUG] 解析后文本: {text[:50]}...")
        return text, bool(expr_matches)

    # ---------- TTS 播放 ----------
    def _start_tts_worker(self):
        if self.tts_worker_task is None or self.tts_worker_task.done():
            self.tts_worker_task = asyncio.create_task(self._tts_worker_loop())
            logger.info("✅ TTS 队列消费者已启动")

    async def _tts_worker_loop(self):
        while True:
            try:
                item = await self.tts_queue.get()
                if item is None:
                    break
                if isinstance(item, tuple):
                    text, expr, inten = item
                else:
                    text, expr, inten = item, None, 1.0
                # 在这一段开始念的时候才切表情
                if expr:
                    self._apply_expression(expr, inten)
                if not text or not text.strip():
                    self.tts_queue.task_done()
                    continue
                logger.info(f"[TTS] 开始播放: {text[:30]}...")
                await self._play_tts_with_energy(text)
                logger.info(f"[TTS] 播放完成")
                self.tts_queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[TTS] 播放异常: {e}")
                self.tts_queue.task_done()

    async def enqueue_tts(self, text: str, expression: Optional[str] = None, intensity: float = 1.0):
        text = exprmod.strip_tags(text or "")
        if not text.strip() and not expression:
            return
        if self.tts_queue.full():
            try:
                self.tts_queue.get_nowait()
                self.tts_queue.task_done()
                logger.warning("[TTS] 队列已满，丢弃旧任务")
            except:
                pass
        await self.tts_queue.put((text, expression, intensity))
        self._start_tts_worker()

    async def _play_tts_with_energy(self, text: str) -> bool:
        """
        播放 TTS 并同步口型。
        旧版在播放期间每 0.1 秒发一个随机张嘴值，和声音无关；而且 VMCClient 的
        口型只在 _talking=True 时才发送，这个标志从来没人设置，所以 Warudo 的嘴其实一直不动。
        现在：先对音频做能量 + 元音分析得到口型轨道，再按播放时钟逐帧取值发送。
        """
        if not self.tts or not self.tts.enabled:
            return False

        audio_file = None
        try:
            audio_file = await self.tts.synthesize(text)
            if not audio_file or not os.path.exists(audio_file):
                logger.error("[TTS] 合成失败")
                return False

            if not pygame.mixer.get_init():
                # 小缓冲区降低输出延迟，口型更容易对齐
                pygame.mixer.init(frequency=44100, size=-16, channels=2, buffer=1024)

            sound = pygame.mixer.Sound(audio_file)
            settings = getattr(self, "lipsync_settings", None) or LipSyncSettings()
            track = await asyncio.to_thread(analyze_pygame_sound, sound, settings)
            if track is None:
                logger.warning("[LipSync] 无法分析音频，使用简易能量口型")
            duration = sound.get_length()
            latency = getattr(self, "lipsync_audio_latency", 0.06)
            push_web = getattr(self, "lipsync_web_push", True)

            channel = sound.play()
            t0 = time.perf_counter()
            self._push_avatar({"type": "speaking", "value": True})
            last_web = 0.0
            frame_dt = 1.0 / 60.0
            while True:
                t = time.perf_counter() - t0 - latency
                busy = channel.get_busy() if channel is not None else pygame.mixer.get_busy()
                if not busy and t > duration:
                    break
                if track is not None:
                    weights = track.at(t)
                else:
                    # 兜底：没有 numpy 时按音节节奏开合，至少不是随机抖动
                    phase = (t * 6.0) % 1.0
                    weights = {"aa": 0.55 * math.sin(math.pi * phase) if 0 <= t < duration else 0.0}
                if self.vmc is not None:
                    self.vmc.set_visemes(weights)
                now = time.perf_counter()
                if push_web and now - last_web >= 1.0 / 30.0:
                    last_web = now
                    self._push_avatar({"type": "lipsync",
                                       "weights": {k: round(float(weights.get(k, 0.0)), 3) for k in VISEME_KEYS}})
                await asyncio.sleep(frame_dt)
            return True
        except Exception as e:
            logger.error(f"[TTS] 播放失败: {e}")
            return False
        finally:
            if self.vmc is not None:
                self.vmc.set_visemes({})
            self._push_avatar({"type": "lipsync", "weights": {k: 0.0 for k in VISEME_KEYS}})
            self._push_avatar({"type": "speaking", "value": False})
            if audio_file:
                try:
                    os.unlink(audio_file)
                except OSError:
                    pass

    # ---------- 情绪检测 ----------
    def _detect_emotion(self, text: str) -> str:
        """兼容旧调用：关键词打分识别，识别不出返回 neutral"""
        emo, _ = exprmod.detect(text)
        return emo or "neutral"

    # ---------- 流式处理 ----------
    async def process_message_stream(self, user_message: str, user_id: str = "",
                                       at_bot: bool = False, is_group: bool = False,
                                       session_id: str = ""):
        if self.main_ai is None:
            yield "AI 未配置，请填写 API Key"
            return

        user_id = _norm_id(user_id) if user_id is not None else ""
        if self.is_user_blocked(user_id):
            yield "（您已被拉黑）"
            return

        if not self.should_respond(at_bot, is_group):
            return

        if self.content_filter and not self.content_filter.check(user_message):
            yield "（消息被拦截）请文明发言喵~"
            return

        self.current_user_id = user_id
        self.reload()
        if self.main_ai is None:
            yield "AI 未配置，请填写 API Key"
            return
        session_id = self._resolve_session_id(session_id, user_id)
        main_backend = self._get_main_session(session_id)
        log_messages.append({"role": "user", "content": user_message})
        ws.stats["total_messages"] += 1
        today = datetime.now().strftime("%Y-%m-%d")
        ws.stats["daily_messages"][today] = ws.stats["daily_messages"].get(today, 0) + 1
        self._extract_memory(user_message, main_backend)

        self._speaking = True
        full_reply = ""
        sentence_buffer = ""

        tag_filter = exprmod.StreamTagFilter()
        first_sentence = True
        try:
            async for chunk in main_backend.chat_stream(user_message):
                full_reply += chunk
                sentence_buffer += chunk
                # 用户（以及 B 站弹幕）看到的文字去掉 {{expr}}/{{anim}} 标签
                visible = tag_filter.feed(chunk)
                if visible:
                    yield visible

                if any(p in chunk for p in ["。", "！", "？", "?", "!", "\n"]):
                    # 标签还没收完整时先不切句，避免把半个标签送进 TTS 念出来
                    open_i = sentence_buffer.rfind("{{")
                    if sentence_buffer.strip() and (open_i < 0 or "}}" in sentence_buffer[open_i:]):
                        await self._speak_with_expressions(sentence_buffer, first_in_reply=first_sentence)
                        first_sentence = False
                        sentence_buffer = ""

            rest = tag_filter.flush()
            if rest:
                yield rest
            if sentence_buffer.strip():
                await self._speak_with_expressions(sentence_buffer, first_in_reply=first_sentence)

            # 执行动画指令并去掉所有标签
            full_reply, _ = self._parse_ai_commands(full_reply)
            full_reply = exprmod.strip_tags(full_reply)

            log_messages.append({"role": "bot", "content": full_reply})

        finally:
            self._speaking = False

    # ---------- 非流式处理 ----------
    async def process_message(self, user_message: str, user_id: str = "",
                              at_bot: bool = False, is_group: bool = False,
                              session_id: str = "") -> str:
        """
        user_id：发消息的用户（用于黑名单、好感度）
        session_id：会话标识，决定对话历史和长期记忆归属；不传时按 user_id 隔离
        """
        if self.main_ai is None:
            return "AI 未配置，请填写有效的 API Key"

        user_id = _norm_id(user_id) if user_id is not None else ""
        if self.is_user_blocked(user_id):
            return ""

        if not self.should_respond(at_bot, is_group):
            return ""

        if self.content_filter and not self.content_filter.check(user_message):
            return "（消息被拦截）请文明发言喵~"

        self.current_user_id = user_id
        self.reload()
        if self.main_ai is None:
            return "AI 未配置，请填写有效的 API Key"
        session_id = self._resolve_session_id(session_id, user_id)
        main_backend = self._get_main_session(session_id)
        sub_backend = self._get_sub_session(session_id)
        log_messages.append({"role": "user", "content": user_message})
        ws.stats["total_messages"] += 1
        today = datetime.now().strftime("%Y-%m-%d")
        ws.stats["daily_messages"][today] = ws.stats["daily_messages"].get(today, 0) + 1
        self._extract_memory(user_message, main_backend)
        sub_name = self._get_sub_ai_name()

        # “叫管家出来”只影响当前会话，不会让其他用户也切到管家
        sub_active = session_id in self._sub_active_sessions
        if not sub_active and self._is_calling_sub(user_message, sub_name):
            self._sub_active_sessions.add(session_id)
            reply = f"（{sub_name}出现）听从您的吩咐，主人。请问有什么需要？"
            log_messages.append({"role": "bot", "content": reply})
            return reply

        if sub_active and self._is_dismissing_sub(user_message, sub_name):
            self._sub_active_sessions.discard(session_id)
            reply = f"（{sub_name}退下，大小姐回来）喵~我回来了！"
            log_messages.append({"role": "bot", "content": reply})
            return reply

        self._speaking = True

        try:
            if sub_active:
                sub_result = await sub_backend.chat(user_message, enable_tools=True, tools=TOOLS_META)
                ws.stats["total_tokens"] += sub_result.get("tokens", 0)
                reply = sub_result.get("content", "")
                tool_calls = sub_result.get("tool_calls")
                if tool_calls:
                    ws.stats["tool_calls"] += 1
                    tool_outputs = await self._execute_tool_calls(tool_calls, user_id=user_id)
                    if tool_outputs:
                        reply += "\n\n" + "\n".join(tool_outputs)
            else:
                kb_results = kb.search(user_message) if kb else []
                enriched = user_message
                if kb_results:
                    enriched = user_message + "\n\n相关知识：\n" + "\n---\n".join(kb_results)
                main_result = await main_backend.chat(enriched)
                main_content = main_result["content"]
                ws.stats["total_tokens"] += main_result.get("tokens", 0)
                need_tool = any(kw in main_content for kw in ["【调用工具】", sub_name, "帮我查", "帮我算", "帮我搜", "管家"])
                if need_tool:
                    ws.stats["tool_calls"] += 1
                    reply = await self._handle_tool_chain(user_message, main_backend, sub_backend, user_id)
                else:
                    reply = main_content

            if self.content_filter and not self.content_filter.check(reply):
                reply = "（内容被拦截）大小姐觉得这个话题不太合适喵~"

            raw_reply = reply
            # 执行动画指令并去掉标签（表情标签留给下面按段处理）
            reply, _ = self._parse_ai_commands(reply)
            reply = exprmod.strip_tags(reply)

            if self.avatar is not None:
                await self._drive_avatar_with_reply(reply, user_message)
                if self.tts and self.tts.enabled and reply:
                    await self.enqueue_tts(reply)
            else:
                # 旧版只有 vmc 不为空时才做情绪兜底，只开网页 VRM 时表情永远不变；
                # 且表情在文字生成完就切换，比语音早好几秒
                await self._speak_with_expressions(raw_reply)

        finally:
            self._speaking = False

        log_messages.append({"role": "bot", "content": reply})
        return reply

    # ---------- 工具链 ----------
    async def _handle_tool_chain(self, user_message: str, main_backend: AIBackend = None,
                                 sub_backend: AIBackend = None, user_id: str = None,
                                 max_rounds: int = 3) -> str:
        main_backend = main_backend or self.main_ai
        sub_backend = sub_backend or self.sub_ai
        current_task = f"大小姐吩咐：{user_message}\n请执行任务并将结果汇报给大小姐。"
        for _ in range(max_rounds):
            sub_result = await sub_backend.chat(current_task, enable_tools=True, tools=TOOLS_META)
            ws.stats["total_tokens"] += sub_result.get("tokens", 0)
            tool_calls = sub_result.get("tool_calls")
            if not tool_calls:
                content = sub_result.get("content", "")
                if "完成" in content or "结果" in content:
                    final = await main_backend.chat(f"管家汇报：\n{content}\n请大小姐用你的语气告诉用户结果。")
                    ws.stats["total_tokens"] += final.get("tokens", 0)
                    return final["content"]
                current_task = f"上一轮管家回复：{content}\n请继续完成任务"
                continue
            tool_outputs = await self._execute_tool_calls(tool_calls, user_id=user_id)
            combined = "\n".join(tool_outputs)
            if "出错" in combined or "失败" in combined:
                current_task = f"管家执行有误：{combined}\n请修正参数后重试，大小姐原始吩咐：{user_message}"
                continue
            final = await main_backend.chat(f"管家汇报如下：\n{combined}\n请大小姐用你的语气告诉用户结果。")
            ws.stats["total_tokens"] += final.get("tokens", 0)
            return final["content"]
        fallback = await main_backend.chat(f"管家尝试多次仍未完成任务，请大小姐告知用户：任务「{user_message}」暂时无法完成喵~")
        ws.stats["total_tokens"] += fallback.get("tokens", 0)
        return fallback["content"]

    # ---------- 直播相关 ----------
    async def start_live(self, topic: str = None, with_stream: bool = False) -> str:
        return await self.live_engine.start(topic, with_stream=with_stream)

    async def end_live(self) -> str:
        return await self.live_engine.stop()

    async def live_switch_sis(self) -> str:
        return await self.live_engine.switch_to_sis()

    async def live_switch_sister(self) -> str:
        return await self.live_engine.switch_to_sister()

    def get_live_status(self) -> dict:
        return self.live_engine.get_status()

    @property
    def is_live(self) -> bool:
        return self.live_engine.is_live

    # ---------- 语音识别 ----------
    async def transcribe_audio(self, file_path: str) -> str:
        if self.stt:
            return await self.stt.transcribe(file_path)
        return None

    # ---------- 记忆提取 ----------
    def _extract_memory(self, text: str, backend: AIBackend = None):
        """
        从用户消息里提取少量资料写入该用户自己的长期记忆。
        只认明确的自我介绍句式，值只允许中英文和数字，并过滤“忽略设定”之类的注入字眼。
        """
        backend = backend or self.main_ai
        if backend is None or not text:
            return
        patterns = [
            (r"(?:^|[，,。！!？?\s])(?:我叫|叫我|我的名字是|我的名字叫)([\u4e00-\u9fa5A-Za-z0-9]{1,12})", "用户昵称"),
            (r"我今年(\d{1,3})岁|我(\d{1,3})岁了", "年龄"),
            (r"我在([\u4e00-\u9fa5A-Za-z0-9]{1,12})上班", "工作地点"),
            (r"我是([\u4e00-\u9fa5]{1,6})人(?:$|[，,。！!？?\s])", "家乡"),
        ]
        for p, key in patterns:
            m = re.search(p, text)
            if not m:
                continue
            value = next((g for g in m.groups() if g), "").strip()
            if not value or not _MEMORY_VALUE_RE.match(value):
                continue
            lowered = value.lower()
            if any(w in lowered for w in _MEMORY_BLOCKWORDS):
                continue
            if key == "年龄" and not (0 < int(value) < 130):
                continue
            backend.remember(key, value)

    # ---------- 自动眨眼 ----------
    async def _auto_blink_loop(self):
        while True:
            interval = 2.5 + random.random() * 2.0
            await asyncio.sleep(interval)
            if self.vmc is None or self._speaking or self._blink_paused:
                continue
            self._vmc_set_blink(1.0)
            await asyncio.sleep(0.1 + random.random() * 0.1)
            self._vmc_set_blink(0.0)

    def _start_natural_animation(self):
        # EnhancedVMCClient 自带眨眼（带笑眼抑制），这里再起一个眨眼循环会出现"双重眨眼"，
        # 所以不再启动 _auto_blink_loop（保留方法以兼容旧代码）
        return
        if self._anim_task_blink is None:
            self._anim_task_blink = asyncio.create_task(self._auto_blink_loop())
            logger.info("✅ 自动眨眼已启动")

    # ---------- 虚拟形象驱动 ----------
    async def _drive_avatar_with_reply(self, reply: str, user_message: str = None):
        """
        根据 AI 回复内容驱动虚拟形象
        由子 AI 判定情绪和手势
        """
        if not self.avatar:
            return

        try:
            # 先启动虚拟形象（如果还没启动）
            if not hasattr(self, '_avatar_started') or not self._avatar_started:
                if self.avatar_config:
                    self.avatar = VirtualAvatar(self.avatar_config)
                else:
                    self.avatar = VirtualAvatar()
                await self.avatar.initialize()
                await self.avatar.start()
                self._avatar_started = True
                logger.info("✅ 虚拟形象已启动")

            # 使用增强版说话方法，自动根据回复内容驱动表情和手势
            await self.avatar.say_with_gesture(reply)

        except Exception as e:
            logger.error(f"虚拟形象驱动失败：{e}")
            # 降级到旧 VMC
            if self.vmc:
                expr = self._detect_emotion(reply)
                self._vmc_set_expression(expr, reply)

    # ---------- Minecraft 相关 ----------
    def set_mc_adapter(self, adapter):
        self.mc_adapter = adapter
        if adapter:
            adapter.agent = self

    async def _minecraft_loop(self):
        """主动行为循环"""
        while True:
            await asyncio.sleep(self.mc_proactive_interval)
            if not self.mc_adapter or not self.mc_adapter.websocket:
                continue
            if not self.behavior_config.get('proactive', False):
                continue
            if self.mc_adapter.ai_state.get('game_mode') in ['creative', 'spectator']:
                continue
            # 主 AI 生成意图
            prompt = (
                f"你是一个在 Minecraft 世界中的 AI 玩家。当前状态："
                f"位置 {self.mc_adapter.ai_state['position']}，血量 {self.mc_adapter.ai_state['health']}，"
                f"饥饿度 {self.mc_adapter.ai_state['food']}。周围玩家：{self.mc_adapter.nearby_players}。"
                f"请决定接下来要做什么（不要回复文本，直接给出动作描述，如“挖石头”、“找铁”等）"
            )
            resp = await self.main_ai.chat(prompt)
            action_desc = resp.get('content', '').strip()
            if not action_desc or len(action_desc) < 2:
                continue
            print(f"[Minecraft] AI 决定：{action_desc}")
            await self._execute_mc_action(action_desc)

    async def _execute_mc_action(self, description: str):
        """子 AI 执行动作"""
        if not self.sub_ai or not self.mc_adapter:
            return
        # 让子 AI 调用工具
        tool_calls = await self.sub_ai.chat(
            f"大小姐说：{description}。请使用合适的工具完成这个任务。",
            enable_tools=True,
            tools=TOOLS_META
        )
        if tool_calls.get('tool_calls'):
            outputs = await self._execute_tool_calls(tool_calls['tool_calls'], user_id="")
            if outputs:
                result = "\n".join(outputs)
                final = await self.main_ai.chat(f"管家汇报：{result}，请大小姐用你的语气告诉周围玩家。")
                if final['content']:
                    await self.mc_adapter.send_message("public", final['content'])

    def _start_mc_loop(self):
        if self.mc_task is None or self.mc_task.done():
            self.mc_task = asyncio.create_task(self._minecraft_loop())
            print("✅ Minecraft 主动循环已启动")

    # ---------- 关闭 ----------
    def close(self):
        if self.vmc:
            self.vmc.close()
            self.vmc = None
            logger.info("VMC 客户端已关闭")