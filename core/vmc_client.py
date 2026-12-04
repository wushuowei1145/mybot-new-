"""
增强版 VMC 虚拟形象客户端
参考 Neuro-sama 项目，实现更生动、自然的虚拟形象控制

核心功能:
1. 丰富的表情系统 (50+ 预定义表情)
2. 自然的眨眼和眼神追踪
3. 呼吸和 idle 动画
4. 口型同步 (多种口型混合)
5. 身体微动和姿态
6. 情绪驱动的表情过渡
7. 平滑插值系统
"""

import socket
import struct
import threading
import time
import math
import random
import logging
from typing import Dict, List, Optional, Tuple, Set
from dataclasses import dataclass, field
from enum import Enum
import asyncio

logger = logging.getLogger(__name__)


# ============= 表情定义 =============

class EmotionType(str, Enum):
    """基础情绪类型"""
    NEUTRAL = "neutral"      # 平静
    HAPPY = "happy"          # 开心
    EXCITED = "excited"      # 兴奋
    ANGRY = "angry"          # 生气
    SAD = "sad"              # 难过
    SURPRISED = "surprised"  # 惊讶
    CONFUSED = "confused"    # 困惑
    DISGUSTED = "disgusted"  # 厌恶
    FEARFUL = "fearful"      # 害怕
    EMBARRASSED = "embarrassed"  # 害羞
    PROUD = "proud"          # 得意
    SLEEPY = "sleepy"        # 困倦
    PLAYFUL = "playful"      # 调皮
    LOVE = "love"            # 爱意
    DETERMINED = "determined"  # 决心


# 完整的表情别名映射 (兼容 VRM0.x/1.0 和各种模型)
EXPRESSIONS: Dict[str, List[str]] = {
    # 基础表情
    "neutral":   ["neutral", "Neutral", "calm", "Calm"],
    "happy":     ["happy", "Happy", "Joy", "joy", "smile", "Smile"],
    "angry":     ["angry", "Angry", "mad", "Mad"],
    "sad":       ["sad", "Sad", "Sorrow", "sorrow", "cry", "Cry"],
    "surprised": ["surprised", "Surprised", "shock", "Shock", "wow", "Wow"],
    # 注意：旧版这里还有 "开心"，在 all 模式下会把"放松"发到模型的"开心"形态键上
    "relaxed":   ["relaxed", "Relaxed", "Fun", "fun", "放松"],

    # 扩展表情
    "excited":   ["excited", "Excited", "兴奋", "激动"],
    "confused":  ["confused", "Confused", "困惑", "疑问"],
    "disgusted": ["disgusted", "Disgusted", "厌恶", "讨厌"],
    "fearful":   ["fearful", "Fearful", "害怕", "恐惧"],
    "embarrassed": ["embarrassed", "Embarrassed", "害羞", "脸红", "blush", "Blush"],
    "proud":     ["proud", "Proud", "得意", "傲慢"],
    "sleepy":    ["sleepy", "Sleepy", "困倦", "瞌睡"],
    "playful":   ["playful", "Playful", "调皮", "恶作剧"],
    "love":      ["love", "Love", "爱意", "爱心", "heart"],
    "determined": ["determined", "Determined", "决心", "认真"],
}

# 口型/视素 (更丰富的口型支持)
VISEMES: Dict[str, List[str]] = {
    "aa": ["aa", "A", "あ", "ア"],           # 啊
    "ih": ["ih", "I", "い", "イ"],           # 咿
    "ou": ["ou", "U", "う", "ウ"],           # 呜
    "ee": ["ee", "E", "え", "エ"],           # 诶
    "oh": ["oh", "O", "お", "オ"],           # 哦
    "nn": ["nn", "N", "ん", "ン"],           # 嗯 (鼻音)
    "pa": ["pa", "P", "B"],                   # 双唇音
    "fu": ["fu", "F", "V"],                   # 唇齿音
    "ka": ["ka", "K", "G"],                   # 软腭音
    "sa": ["sa", "S", "Z"],                   # 齿龈音
    "rest": ["rest", "R"],                    # 休息/闭合
}

# ============= 输出名字风格 =============
# VMC 协议里 Blend/Val 的名字就是接收端模型的 BlendShape/Expression 名。
# 旧实现把每个逻辑表情的所有别名（A、aa、あ、ア……）全部发出去，
# 一帧上百条消息；而且模型若同时有 "A" 和 "あ" 两套形态键，会被叠加两次导致嘴型夸张变形。
# 现在按 vmc.blendshape_style 只发一套标准名字：
#   vrm0（默认，VMC 协议/Warudo/VSeeFace 通用的 VRM0 预设名） / vrm1 / all（旧行为）
VRM0_NAMES: Dict[str, str] = {
    "neutral": "Neutral", "happy": "Joy", "angry": "Angry", "sad": "Sorrow",
    "relaxed": "Fun", "surprised": "Surprised",
    "aa": "A", "ih": "I", "ou": "U", "ee": "E", "oh": "O",
    "blink": "Blink", "blinkLeft": "Blink_L", "blinkRight": "Blink_R",
}
VRM1_NAMES: Dict[str, str] = {
    "neutral": "neutral", "happy": "happy", "angry": "angry", "sad": "sad",
    "relaxed": "relaxed", "surprised": "surprised",
    "aa": "aa", "ih": "ih", "ou": "ou", "ee": "ee", "oh": "oh",
    "blink": "blink", "blinkLeft": "blinkLeft", "blinkRight": "blinkRight",
}
# 扩展表情在标准 VRM 模型上没有对应形态键，映射到最接近的标准表情
EXPRESSION_FALLBACK: Dict[str, Tuple[str, float]] = {
    "excited": ("happy", 1.0), "confused": ("surprised", 0.5), "disgusted": ("angry", 0.6),
    "fearful": ("surprised", 0.8), "embarrassed": ("happy", 0.6), "proud": ("happy", 0.7),
    "sleepy": ("relaxed", 0.8), "playful": ("happy", 0.8), "love": ("happy", 1.0),
    "determined": ("angry", 0.4),
}


def euler_to_quat(x_deg: float, y_deg: float, z_deg: float) -> Tuple[float, float, float, float]:
    """Unity 欧拉角（度，ZXY 顺序）转四元数 (x, y, z, w)，与 VMC 协议坐标系一致"""
    hx, hy, hz = (math.radians(v) * 0.5 for v in (x_deg, y_deg, z_deg))
    cx, sx = math.cos(hx), math.sin(hx)
    cy, sy = math.cos(hy), math.sin(hy)
    cz, sz = math.cos(hz), math.sin(hz)
    # Unity: q = qy * qx * qz
    qx = cy * sx * cz + sy * cx * sz
    qy = sy * cx * cz - cy * sx * sz
    qz = cy * cx * sz - sy * sx * cz
    qw = cy * cx * cz + sy * sx * sz
    n = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw) or 1.0
    return (qx / n, qy / n, qz / n, qw / n)


# 眨眼类型
BLINKS: Dict[str, List[str]] = {
    "blink":       ["blink", "Blink", "眨眼"],
    "blinkLeft":   ["blinkLeft", "Blink_L", "左眨眼"],
    "blinkRight":  ["blinkRight", "Blink_R", "右眨眼"],
    "blinkSmall":  ["blinkSmall", "小眨眼"],  # 微眨眼
    "wink":        ["wink", "Wink", " wink"],  # 单眼眨眼
}

# 特殊表情/效果
SPECIAL_EFFECTS: Dict[str, List[str]] = {
    "sparkle":  ["sparkle", "眼睛闪闪", "星星眼"],
    "sweat":    ["sweat", "Sweat", "汗", "冷汗"],
    "angry_mark": ["angry_mark", "青筋", "愤怒标记"],
    "sleepy":   ["zzz", "睡眠", "困"],
    "music":    ["music", "音符", "开心音符"],
    "heart":    ["heart", "爱心", "爱心眼"],
    "dizzy":    ["dizzy", "晕", "圈圈眼"],
}


# ============= 数据结构 =============

@dataclass
class ExpressionState:
    """表情状态"""
    name: str = "neutral"
    intensity: float = 0.0
    target_intensity: float = 0.0
    transition_time: float = 0.0  # 过渡时间 (秒)
    start_time: float = 0.0  # 开始时间


@dataclass
class VisemeState:
    """口型状态"""
    name: str = "aa"
    intensity: float = 0.0
    decay: float = 0.1  # 衰减速度


@dataclass
class BlinkState:
    """眨眼状态"""
    is_blinking: bool = False
    blink_intensity: float = 0.0
    blink_phase: float = 0.0  # 眨眼相位 0-1
    next_blink_time: float = 0.0
    blink_interval: Tuple[float, float] = (2.0, 5.0)  # 眨眼间隔范围


@dataclass
class BreathState:
    """呼吸状态"""
    phase: float = 0.0
    speed: float = 0.5  # 呼吸速度
    depth: float = 0.3  # 呼吸深度
    chest_expansion: float = 0.0
    shoulder_movement: float = 0.0


@dataclass
class IdleState:
    """Idle 动画状态"""
    sway_phase: float = 0.0
    sway_amount: float = 0.02  # 摇摆幅度
    head_tilt: float = 0.0
    body_tilt: float = 0.0
    eye_saccade_x: float = 0.0
    eye_saccade_y: float = 0.0
    last_saccade_time: float = 0.0
    saccade_interval: float = 1.0  # 眼球微动间隔


@dataclass
class BodyState:
    """身体姿态状态"""
    head_x: float = 0.0
    head_y: float = 0.0
    head_z: float = 0.0
    head_rot_x: float = 0.0
    head_rot_y: float = 0.0
    head_rot_z: float = 0.0
    chest_x: float = 0.0
    chest_y: float = 0.0
    chest_z: float = 0.0
    spine_rotation: float = 0.0


@dataclass
class ArmState:
    """手臂状态"""
    # 左臂
    left_shoulder_x: float = 0.0
    left_shoulder_y: float = 0.0
    left_shoulder_z: float = 0.0
    left_elbow: float = 0.0
    left_wrist: float = 0.0

    # 右臂
    right_shoulder_x: float = 0.0
    right_shoulder_y: float = 0.0
    right_shoulder_z: float = 0.0
    right_elbow: float = 0.0
    right_wrist: float = 0.0

    # 当前手势
    current_gesture: str = "neutral"
    gesture_phase: float = 0.0


# ============= 手势定义 =============

# 旧版把 (0.3, 0.8, 0.0) 这种数直接当作四元数的 x/y/z、w 固定为 1 发出去，
# 既不是角度也没有归一化，接收端会把手臂扭成奇怪的角度。
# 现在统一用"相对 T-Pose 的 Unity 欧拉角（度）"描述，发送前转换为归一化四元数。
# VRM 模型在 Unity 中面朝 +Z：左臂沿 -X，右臂沿 +X。
#   上臂 Z 轴：左臂 +、右臂 - 为向下放；肘部 Y 轴：左 +、右 - 为向前弯。
# 角度因模型比例不同可能需要微调（agents.yaml 的 vmc.gesture_overrides 可覆盖）。
GESTURES: Dict[str, Dict[str, Tuple[float, float, float]]] = {
    # 自然站立：双臂放下、手肘微弯
    "neutral": {
        "LeftUpperArm": (0, 0, 68), "LeftLowerArm": (0, 12, 0),
        "RightUpperArm": (0, 0, -68), "RightLowerArm": (0, -12, 0),
    },
    "wave_left": {
        "LeftUpperArm": (0, 10, -20), "LeftLowerArm": (0, 20, -95),
        "RightUpperArm": (0, 0, -68), "RightLowerArm": (0, -12, 0),
    },
    "wave_right": {
        "LeftUpperArm": (0, 0, 68), "LeftLowerArm": (0, 12, 0),
        "RightUpperArm": (0, -10, 20), "RightLowerArm": (0, -20, 95),
    },
    "wave_both": {
        "LeftUpperArm": (0, 10, -20), "LeftLowerArm": (0, 20, -95),
        "RightUpperArm": (0, -10, 20), "RightLowerArm": (0, -20, 95),
    },
    "hands_on_hips": {
        "LeftUpperArm": (0, -25, 55), "LeftLowerArm": (0, 110, 0),
        "RightUpperArm": (0, 25, -55), "RightLowerArm": (0, -110, 0),
    },
    "pray": {
        "LeftUpperArm": (0, 35, 70), "LeftLowerArm": (0, 115, 0),
        "RightUpperArm": (0, -35, -70), "RightLowerArm": (0, -115, 0),
    },
    "raise_hand": {
        "LeftUpperArm": (0, 0, 68), "LeftLowerArm": (0, 12, 0),
        "RightUpperArm": (0, 0, 75), "RightLowerArm": (0, -10, 10),
    },
    "point_left": {
        "LeftUpperArm": (0, 45, 10), "LeftLowerArm": (0, 10, 0),
        "RightUpperArm": (0, 0, -68), "RightLowerArm": (0, -12, 0),
    },
    "point_right": {
        "LeftUpperArm": (0, 0, 68), "LeftLowerArm": (0, 12, 0),
        "RightUpperArm": (0, -45, -10), "RightLowerArm": (0, -10, 0),
    },
    "arms_crossed": {
        "LeftUpperArm": (0, 40, 65), "LeftLowerArm": (0, 125, 0),
        "RightUpperArm": (0, -40, -65), "RightLowerArm": (0, -125, 0),
    },
    "dance_up_left": {
        "LeftUpperArm": (0, 0, -60), "LeftLowerArm": (0, 0, -20),
        "RightUpperArm": (0, 20, -55), "RightLowerArm": (0, -90, 0),
    },
    "dance_up_right": {
        "LeftUpperArm": (0, -20, 55), "LeftLowerArm": (0, 90, 0),
        "RightUpperArm": (0, 0, 60), "RightLowerArm": (0, 0, 20),
    },
    "heart_left": {
        "LeftUpperArm": (0, 30, 40), "LeftLowerArm": (0, 100, -30),
        "RightUpperArm": (0, 0, -68), "RightLowerArm": (0, -12, 0),
    },
    "heart_both": {
        "LeftUpperArm": (0, 30, 40), "LeftLowerArm": (0, 100, -30),
        "RightUpperArm": (0, -30, -40), "RightLowerArm": (0, -100, 30),
    },
}
ARM_BONES = ("LeftUpperArm", "LeftLowerArm", "RightUpperArm", "RightLowerArm")


# ============= 工具函数 =============

def _osc_string(s: str) -> bytes:
    """OSC 字符串编码"""
    data = s.encode("utf-8") + b"\x00"
    pad = (4 - (len(data) % 4)) % 4
    return data + (b"\x00" * pad)


def _osc_message(address: str, *args) -> bytes:
    """编码单条 OSC 消息"""
    type_tags = ","
    payload = b""
    for a in args:
        if isinstance(a, (float, int)):
            type_tags += "f"
            payload += struct.pack(">f", float(a))
        elif isinstance(a, str):
            type_tags += "s"
            payload += _osc_string(a)
        else:
            raise TypeError(f"不支持的 OSC 参数类型：{type(a)}")
    return _osc_string(address) + _osc_string(type_tags) + payload


def _osc_bundle(*messages: bytes) -> bytes:
    """打包 OSC bundle"""
    out = b"#bundle\x00" + struct.pack(">Q", 1)  # 立即执行
    for m in messages:
        out += struct.pack(">i", len(m)) + m
    return out


def lerp(a: float, b: float, t: float) -> float:
    """线性插值"""
    return a + (b - a) * max(0.0, min(1.0, t))


def smoothstep(a: float, b: float, t: float) -> float:
    """平滑插值"""
    t = max(0.0, min(1.0, t))
    t = t * t * (3 - 2 * t)
    return a + (b - a) * t


def clamp(value: float, min_val: float, max_val: float) -> float:
    """限制值范围"""
    return max(min_val, min(max_val, value))


# ============= 增强版 VMC 客户端 =============

class EnhancedVMCClient:
    """
    VMC 协议发送端（发给 Warudo / VSeeFace 等）。

    设计要点（与旧版的区别）：
    - 所有形态键按"逻辑名"维护目标值，每帧做指数平滑后按 blendshape_style 输出一套标准名字；
    - 每帧发送"有变化的值，包括 0"，并每秒全量刷新一次。旧版跳过 0 值，
      导致嘴巴、表情、眨眼一旦张开/出现就再也收不回来（接收端保留最后一个值）；
    - 口型支持五元音混合权重（set_visemes），由音频分析驱动；
    - 不再强制 Neutral=1（会和其他表情叠加）；
    - 骨骼默认不发送（send_bones=False）：Warudo 自己的待机动画/动捕会控制身体，
      我们只发几根骨骼反而会和它"抢"，出现抽搐、手臂瞬移。需要时再在配置里打开。
    """

    def __init__(
        self,
        ip: str = "127.0.0.1",
        port: int = 39539,
        stream_hz: float = 60.0,
        enable_idle: bool = True,
        enable_breathing: bool = True,
        enable_blink: bool = True,
        enable_saccade: bool = True,
        blendshape_style: str = "vrm0",
        send_bones: bool = False,
        expression_hold: float = 4.0,
        gesture_overrides: Optional[dict] = None,
        expression_names: Optional[dict] = None,
        expression_weights: Optional[dict] = None,
        talking_expression_scale: float = 0.7,
        expression_tail: float = 1.5,
    ):
        self.ip = ip
        self.port = int(port)
        self.stream_hz = float(stream_hz)
        self.enable_idle = enable_idle
        self.enable_breathing = enable_breathing
        self.enable_blink = enable_blink
        self.enable_saccade = enable_saccade
        self.blendshape_style = (blendshape_style or "vrm0").lower()
        self.send_bones = bool(send_bones)
        self.expression_hold = float(expression_hold)
        # 说话结束后表情再保持多久才回落（旧版从"设置时刻"起算 3~4 秒，长句说到一半表情就没了）
        self.expression_tail = float(expression_tail)
        # 说话时把表情压到这个比例：VRM0 的 Joy/Angry 等预设大多带嘴型，和 A/I/U/E/O 叠加会把嘴拉坏
        self.talking_expression_scale = clamp(float(talking_expression_scale), 0.0, 1.0)
        # 逻辑名 → 模型里的实际形态键名（可为列表），例如 {surprised: "Surprised"} 或 {happy: ["Joy", "Smile"]}
        self.expression_names: Dict[str, List[str]] = {}
        for k, v in (expression_names or {}).items():
            names = [v] if isinstance(v, str) else [str(x) for x in (v or [])]
            self.expression_names[str(k)] = names
        # 每个表情的强度上限，例如 {angry: 0.7}
        self.expression_weights: Dict[str, float] = {}
        for k, v in (expression_weights or {}).items():
            try:
                self.expression_weights[str(k)] = clamp(float(v), 0.0, 1.0)
            except (TypeError, ValueError):
                pass

        self.gestures = {k: dict(v) for k, v in GESTURES.items()}
        for name, bones in (gesture_overrides or {}).items():
            try:
                self.gestures.setdefault(name, {}).update(
                    {b: tuple(float(x) for x in rot) for b, rot in bones.items()})
            except Exception as e:
                logger.warning("[EnhancedVMC] gesture_overrides.%s 无效: %s", name, e)

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._stream_thread: Optional[threading.Thread] = None

        # 逻辑状态：目标值与当前值
        self._expr_target: Dict[str, float] = {k: 0.0 for k in EXPRESSIONS}
        self._expr_value: Dict[str, float] = {k: 0.0 for k in EXPRESSIONS}
        self._expr_name = "neutral"
        self._expr_set_time = 0.0
        self._expr_speed = 6.0  # 1/秒，表情交叉淡入淡出速度

        self._vis_target: Dict[str, float] = {k: 0.0 for k in VISEMES}
        self._vis_value: Dict[str, float] = {k: 0.0 for k in VISEMES}
        self._vis_last_update = 0.0
        self._talking = False
        self._last_talk_time = 0.0
        self._talk_mix = 0.0

        self.blink_state = BlinkState()
        self.blink_state.next_blink_time = time.time() + random.uniform(1.0, 3.0)
        self._forced_blink_value: Optional[float] = None

        self.breath_state = BreathState()
        self.idle_state = IdleState()

        self._gesture = "neutral"
        self._gesture_until = 0.0
        self._arm_current: Dict[str, List[float]] = {
            b: list(self.gestures["neutral"].get(b, (0, 0, 0))) for b in ARM_BONES}
        self._arm_animations_enabled = True

        self._custom_blendshapes: Dict[str, float] = {}
        self._last_sent: Dict[str, float] = {}
        self._last_full_send = 0.0

        # 兼容旧代码访问的属性
        self.state: Dict[str, float] = {}
        self.viseme_queue: List[Tuple[str, float]] = []

        self._start_stream()
        print(f"[EnhancedVMC] 目标 {ip}:{port} @ {stream_hz}Hz，形态键命名={self.blendshape_style}，"
              f"骨骼发送={'开' if self.send_bones else '关'}")

    # ============= 主循环 =============

    def _start_stream(self):
        if self._stream_thread and self._stream_thread.is_alive():
            return
        self._stop_event.clear()
        self._stream_thread = threading.Thread(target=self._stream_loop, daemon=True, name="EnhancedVMCStream")
        self._stream_thread.start()

    def _stream_loop(self):
        interval = 1.0 / max(1.0, self.stream_hz)
        last = time.perf_counter()
        while not self._stop_event.is_set():
            now = time.perf_counter()
            delta = min(0.1, now - last)
            last = now
            try:
                with self._lock:
                    values = self._update(delta, time.time())
                    bones = self._bone_frame(delta, time.time()) if self.send_bones else []
                self._flush(values, bones)
            except Exception as e:
                logger.warning("[EnhancedVMC] 更新错误：%s", e)
            self._stop_event.wait(max(0.0, interval - (time.perf_counter() - now)))

    @staticmethod
    def _approach(cur: float, target: float, rate: float, delta: float) -> float:
        """指数逼近：与帧率无关的平滑"""
        return cur + (target - cur) * (1 - math.exp(-rate * delta))

    def _update(self, delta: float, now: float) -> Dict[str, float]:
        # --- 表情：到时间后自动回到中性；所有表情交叉淡入淡出 ---
        # 回落时机：max(设置后 hold 秒, 说话结束后 tail 秒)，说话期间不会回落
        if self._expr_name != "neutral" and self.expression_hold > 0:
            deadline = max(self._expr_set_time + self.expression_hold, self._last_talk_time + self.expression_tail)
            if now > deadline:
                self._set_expression_target("neutral", 1.0)
                self._expr_speed = 3.0   # 回落比切换慢一些，更自然
        for k in self._expr_value:
            self._expr_value[k] = self._approach(self._expr_value[k], self._expr_target[k], self._expr_speed, delta)

        # --- 口型：目标值由 set_visemes 推送；超过 0.25 秒没有新数据则自动闭嘴 ---
        if now - self._vis_last_update > 0.25:
            for k in self._vis_target:
                self._vis_target[k] = 0.0
        for k in self._vis_value:
            tgt = self._vis_target[k]
            rate = 35.0 if tgt > self._vis_value[k] else 18.0  # 快开慢合
            self._vis_value[k] = self._approach(self._vis_value[k], tgt, rate, delta)
        self._talking = any(v > 0.02 for v in self._vis_value.values())
        if self._talking or now - self._vis_last_update < 0.3 and any(self._vis_target.values()):
            self._last_talk_time = now
        # 说话状态做平滑，避免表情强度随每个音节跳变
        talking_now = now - self._last_talk_time < 0.35
        self._talk_mix = self._approach(self._talk_mix, 1.0 if talking_now else 0.0, 4.0, delta)

        # --- 眨眼 ---
        blink = 0.0
        if self._forced_blink_value is not None:
            blink = self._forced_blink_value
        elif self.enable_blink:
            blink = self._update_blink(delta, now)
        # 笑眼（Joy）等表情本身会闭眼，叠加眨眼会让眼皮穿模，按表情强度削弱眨眼
        eye_closing = max(self._expr_value.get("happy", 0.0), self._expr_value.get("relaxed", 0.0))
        blink *= max(0.0, 1.0 - eye_closing)

        out: Dict[str, float] = {}
        expr_scale = 1.0 - (1.0 - self.talking_expression_scale) * self._talk_mix
        for k, v in self._expr_value.items():
            out[k] = v * expr_scale
        for k, v in self._vis_value.items():
            out[k] = v
        out["blink"] = blink
        out["blinkLeft"] = 0.0
        out["blinkRight"] = 0.0
        for k, v in self._custom_blendshapes.items():
            out[k] = v
        return out

    def _update_blink(self, delta: float, now: float) -> float:
        st = self.blink_state
        if not st.is_blinking:
            if now >= st.next_blink_time:
                st.is_blinking = True
                st.blink_phase = 0.0
            return 0.0
        st.blink_phase += delta / 0.16  # 一次眨眼约 160ms
        if st.blink_phase >= 1.0:
            st.is_blinking = False
            st.blink_phase = 0.0
            # 偶尔连眨两次，更自然
            gap = random.uniform(0.15, 0.3) if random.random() < 0.12 else random.uniform(*st.blink_interval)
            st.next_blink_time = now + gap
            return 0.0
        p = st.blink_phase
        return p / 0.35 if p < 0.35 else max(0.0, 1.0 - (p - 0.35) / 0.65)

    # ============= 骨骼（可选） =============

    def _bone_frame(self, delta: float, now: float) -> List[Tuple[str, Tuple[float, float, float, float]]]:
        bones: List[Tuple[str, Tuple[float, float, float, float]]] = []
        # 呼吸：胸椎轻微前后俯仰（旧版是改 Chest 的位置，会把胸骨"拽"离脊椎）
        br = self.breath_state
        br.speed = 0.35 if not self._talking else 0.45
        br.phase = (br.phase + delta * br.speed * 2 * math.pi) % (2 * math.pi)
        breath = math.sin(br.phase)
        sway_x = sway_y = sway_z = 0.0
        if self.enable_idle:
            st = self.idle_state
            st.sway_phase += delta
            sway_x = math.sin(st.sway_phase * 0.9) * 1.5 + (math.sin(now * 7) * 1.2 if self._talking else 0)
            sway_y = math.sin(st.sway_phase * 0.37) * 4.0
            sway_z = math.sin(st.sway_phase * 0.53) * 2.5
        if self.enable_breathing:
            bones.append(("Spine", euler_to_quat(breath * 0.8, 0, sway_z * 0.2)))
            bones.append(("Chest", euler_to_quat(breath * 1.2, 0, 0)))
        if self.enable_idle:
            bones.append(("Neck", euler_to_quat(sway_x * 0.4, sway_y * 0.4, sway_z * 0.4)))
            bones.append(("Head", euler_to_quat(sway_x * 0.6, sway_y * 0.6, sway_z * 0.6)))

        if self._arm_animations_enabled:
            if self._gesture != "neutral" and self._gesture_until and now > self._gesture_until:
                self._gesture = "neutral"
            pose = self.gestures.get(self._gesture, self.gestures["neutral"])
            neutral = self.gestures["neutral"]
            for b in ARM_BONES:
                tgt = pose.get(b, neutral.get(b, (0, 0, 0)))
                cur = self._arm_current[b]
                for i in range(3):
                    cur[i] = self._approach(cur[i], tgt[i], 5.0, delta)
                # 呼吸带动肩膀/手臂一点点
                bones.append((b, euler_to_quat(cur[0], cur[1], cur[2] + (breath * 0.6 if "Upper" in b else 0))))
        return bones

    # ============= 发送 =============

    def _output_names(self, logical: str) -> List[str]:
        if logical in self.expression_names:
            return self.expression_names[logical]
        if self.blendshape_style == "all":
            group = EXPRESSIONS.get(logical) or VISEMES.get(logical) or BLINKS.get(logical)
            return list(group) if group else [logical]
        table = VRM1_NAMES if self.blendshape_style == "vrm1" else VRM0_NAMES
        return [table.get(logical, logical)]

    def _flush(self, values: Dict[str, float], bones=None):
        now = time.time()
        full = now - self._last_full_send > 1.0
        if full:
            self._last_full_send = now
        messages = []
        for logical, v in values.items():
            v = 0.0 if v < 0.002 else min(1.0, float(v))
            for name in self._output_names(logical):
                last = self._last_sent.get(name)
                if full or last is None or abs(last - v) > 0.002:
                    messages.append(_osc_message("/VMC/Ext/Blend/Val", name, v))
                    self._last_sent[name] = v
        for name, q in bones or []:
            # VMC 的 Bone/Pos 必须带位置；Warudo/VSeeFace 对非 Hips 骨骼只使用旋转
            messages.append(_osc_message("/VMC/Ext/Bone/Pos", name, 0.0, 0.0, 0.0, *q))
        if not messages:
            return
        # 每个 bundle 控制在 ~40 条以内，避免超过 UDP 包大小被丢弃
        chunk = 40
        for i in range(0, len(messages), chunk):
            part = messages[i:i + chunk]
            if i + chunk >= len(messages):
                part = part + [_osc_message("/VMC/Ext/Blend/Apply")]
            self._send(_osc_bundle(*part))

    def _send(self, packet: bytes):
        try:
            self.sock.sendto(packet, (self.ip, self.port))
        except Exception as e:
            logger.debug("[EnhancedVMC] 发送失败：%s", e)

    # ============= 公开接口 =============

    def _set_expression_target(self, emotion: str, intensity: float):
        # 先把所有表情目标清零再设新目标：连续切换时旧表情一定会淡出，不会叠加
        for k in self._expr_target:
            self._expr_target[k] = 0.0
        if emotion != "neutral":
            cap = self.expression_weights.get(emotion, 1.0)
            self._expr_target[emotion] = clamp(intensity, 0.0, 1.0) * cap
        self._expr_name = emotion

    def set_expression(self, emotion: str, intensity: float = 1.0, transition: float = 0.25):
        if isinstance(emotion, EmotionType):
            emotion = emotion.value
        emotion = str(emotion)
        if self.blendshape_style != "all" and emotion in EXPRESSION_FALLBACK:
            base, scale = EXPRESSION_FALLBACK[emotion]
            emotion, intensity = base, intensity * scale
        if emotion not in EXPRESSIONS:
            logger.info("[EnhancedVMC] 未知表情：%s，使用 neutral", emotion)
            emotion = "neutral"
        with self._lock:
            self._set_expression_target(emotion, intensity)
            self._expr_set_time = time.time()
            if transition and transition > 0:
                self._expr_speed = max(2.0, min(20.0, 1.8 / transition))

    def set_visemes(self, weights: Dict[str, float]):
        """设置五元音口型权重（0~1），由音频口型分析每帧调用"""
        with self._lock:
            for k in self._vis_target:
                self._vis_target[k] = clamp(float(weights.get(k, 0.0)), 0.0, 1.0)
            self._vis_last_update = time.time()

    def set_viseme(self, viseme: str, intensity: float = 1.0):
        if viseme == "rest":
            self.set_visemes({})
            return
        if viseme not in VISEMES:
            logger.info("[EnhancedVMC] 未知口型：%s", viseme)
            return
        self.set_visemes({viseme: intensity})

    def add_viseme(self, viseme: str, intensity: float = 1.0):
        self.set_viseme(viseme, intensity)

    def set_mouth_open(self, value: float):
        """只有张嘴程度时，统一用 aa（最通用、所有模型都有）"""
        self.set_visemes({"aa": value})

    def force_blink(self):
        with self._lock:
            if not self.blink_state.is_blinking:
                self.blink_state.is_blinking = True
                self.blink_state.blink_phase = 0.0

    def set_blink(self, intensity: Optional[float]):
        """外部强制眨眼值；传 None 恢复自动眨眼"""
        with self._lock:
            self._forced_blink_value = None if intensity is None else clamp(intensity, 0.0, 1.0)

    def set_talking(self, talking: bool):
        if not talking:
            self.set_visemes({})

    def set_emotion_intensity(self, intensity: float):
        pass

    def set_custom_blendshape(self, name: str, value: float):
        with self._lock:
            self._custom_blendshapes[name] = clamp(value, 0.0, 1.0)

    def set_gesture(self, gesture: str, intensity: float = 1.0, duration: float = 3.0):
        if gesture not in self.gestures:
            logger.info("[EnhancedVMC] 未知手势：%s", gesture)
            return
        with self._lock:
            self._gesture = gesture
            self._gesture_until = time.time() + duration if duration and gesture != "neutral" else 0.0

    def reset_gesture(self):
        with self._lock:
            self._gesture = "neutral"
            self._gesture_until = 0.0

    def set_arm_animation_enabled(self, enabled: bool):
        self._arm_animations_enabled = enabled

    def animate_gesture(self, gesture: str, duration: float = 2.0):
        self.set_gesture(gesture, duration=duration)

    def send_bone(self, bone_name: str,
                  pos: Optional[Tuple[float, float, float]] = None,
                  rot: Optional[Tuple[float, float, float, float]] = None):
        """直接发送一根骨骼（rot 为四元数 x,y,z,w，会自动归一化）"""
        p = tuple(pos) if pos is not None else (0.0, 0.0, 0.0)
        q = tuple(rot) if rot is not None else (0.0, 0.0, 0.0, 1.0)
        n = math.sqrt(sum(c * c for c in q)) or 1.0
        q = tuple(c / n for c in q)
        self._send(_osc_message("/VMC/Ext/Bone/Pos", bone_name, *p, *q))

    def reset_all(self):
        with self._lock:
            self._set_expression_target("neutral", 1.0)
            self._vis_target = {k: 0.0 for k in VISEMES}
            self._custom_blendshapes.clear()
            self._gesture = "neutral"

    def close(self):
        self._stop_event.set()
        if self._stream_thread:
            self._stream_thread.join(timeout=2.0)
        # 关闭前把嘴和表情归零，避免接收端停在最后一帧
        try:
            zeros = {k: 0.0 for k in list(EXPRESSIONS) + list(VISEMES) + ["blink"]}
            self._last_full_send = 0
            self._flush(zeros)
        except Exception:
            pass
        self.sock.close()


# ============= 与现有代码兼容的包装器 =============

class VMCClient:
    """兼容旧 API 的包装器，内部使用 EnhancedVMCClient"""

    def __init__(self, ip="127.0.0.1", port=39539, **kwargs):
        self._enhanced = EnhancedVMCClient(ip=ip, port=port, **kwargs)

    @classmethod
    def from_config(cls, vmc_config: dict) -> "VMCClient":
        c = vmc_config or {}
        return cls(
            ip=c.get("ip", "127.0.0.1"),
            port=c.get("port", 39539),
            stream_hz=c.get("stream_hz", 60.0),
            blendshape_style=c.get("blendshape_style", "vrm0"),
            send_bones=c.get("send_bones", False),
            enable_blink=c.get("auto_blink", True),
            enable_idle=c.get("idle_motion", True),
            enable_breathing=c.get("breathing", True),
            expression_hold=c.get("expression_hold", 4.0),
            gesture_overrides=c.get("gesture_overrides"),
            expression_names=c.get("expression_names"),
            expression_weights=c.get("expression_weights"),
            talking_expression_scale=c.get("talking_expression_scale", 0.7),
            expression_tail=c.get("expression_tail", 1.5),
        )

    @property
    def enhanced(self) -> EnhancedVMCClient:
        return self._enhanced

    def set_expression(self, expression: str, value: float = 1.0):
        self._enhanced.set_expression(expression, value)

    def set_mouth_open(self, value: float):
        # 旧版这里调用 set_viseme，但 _talking 永远为 False，口型从未真正发出去
        self._enhanced.set_mouth_open(value)

    def set_visemes(self, weights: dict):
        self._enhanced.set_visemes(weights)

    def set_blink(self, value: float):
        if value > 0.5:
            self._enhanced.force_blink()

    def set_gesture(self, gesture: str, duration: float = 3.0):
        self._enhanced.set_gesture(gesture, duration=duration)

    def send_bone(self, bone_name: str, pos=None, rot=None):
        self._enhanced.send_bone(bone_name, pos, rot)

    def reset_all(self):
        self._enhanced.reset_all()

    def close(self):
        self._enhanced.close()


if __name__ == "__main__":
    client = EnhancedVMCClient()
    for emo in ["happy", "surprised", "sad", "neutral"]:
        client.set_expression(emo)
        time.sleep(1.5)
    for v in ["aa", "ih", "ou", "ee", "oh"]:
        client.set_viseme(v, 0.8)
        time.sleep(0.3)
    client.close()
