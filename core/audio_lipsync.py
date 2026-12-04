"""
基于音频的口型分析（离线预计算 + 播放时按时间取值）

旧实现在播放 TTS 时每 0.1 秒发一个 random.uniform(0.2, 0.8) 的张嘴值，
和声音毫无关系，看起来就是"乱动嘴"。这里改成：

1. 先把 TTS 音频解码成采样（pygame.sndarray，与播放用的是同一份数据）；
2. 以 60 帧/秒切帧，计算每帧响度（dBFS）→ 张嘴程度，带噪声门限和自适应归一化；
3. 用简化的共振峰估计（F1/F2）给出五个元音口型 aa/ih/ou/ee/oh 的软权重；
4. 对张嘴程度做"快开慢合"（attack/release）平滑，避免抖动；
5. 播放时用声卡时钟（播放开始的 perf_counter）按时间查表，口型和声音对齐。

只依赖 numpy；没有 numpy 或解码失败时返回 None，调用方会退回到简单的能量模式。
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None

VISEME_KEYS = ("aa", "ih", "ou", "ee", "oh")

# 五个元音的典型共振峰（Hz），以成年女声为基准（TTS 角色多为女声）。
# 男声会整体偏低约 15%，可用 lipsync.formant_scale 调整。
VOWEL_FORMANTS = {
    "aa": (850.0, 1400.0),
    "ih": (330.0, 2600.0),
    "ou": (380.0, 950.0),
    "ee": (560.0, 2150.0),
    "oh": (560.0, 1000.0),
}

# 不同口型的 blendshape 张开幅度不同（aa 最大，ih/ee 较扁），
# 这里给每个口型一个上限，避免 ih/ee 拉满时嘴角变形。
VISEME_GAIN = {"aa": 1.0, "ih": 0.75, "ou": 0.8, "ee": 0.8, "oh": 0.9}


@dataclass
class LipSyncSettings:
    fps: float = 60.0                 # 分析帧率
    noise_floor_db: float = -45.0     # 低于这个响度视为静音
    dynamic_range_db: float = 30.0    # 从门限到"完全张嘴"的动态范围
    attack: float = 0.035             # 张嘴的时间常数（秒），越小越灵敏
    release: float = 0.09             # 闭嘴的时间常数（秒）
    gain: float = 1.0                 # 总体张嘴幅度
    min_open: float = 0.0             # 有声音时最小张嘴，>0 可避免小声时嘴不动
    formant_scale: float = 1.0        # 共振峰缩放：男声 0.85，童声 1.15
    vowel_sharpness: float = 6.0      # 元音判定的"果断"程度，越大越接近单一口型
    use_vowels: bool = True           # 关闭后只用 aa 一个口型（最稳妥）

    @classmethod
    def from_config(cls, cfg: Optional[dict]) -> "LipSyncSettings":
        s = cls()
        if not isinstance(cfg, dict):
            return s
        for k in s.__dataclass_fields__:
            if k in cfg:
                try:
                    cur = getattr(s, k)
                    setattr(s, k, type(cur)(cfg[k]))
                except (TypeError, ValueError):
                    logger.warning("lipsync.%s 配置无效: %r", k, cfg[k])
        return s


@dataclass
class LipSyncTrack:
    fps: float
    duration: float
    frames: List[Dict[str, float]] = field(default_factory=list)

    def at(self, t: float) -> Dict[str, float]:
        """返回 t 秒处的口型权重（帧间线性插值）"""
        if not self.frames or t < 0 or t >= self.duration:
            return {k: 0.0 for k in VISEME_KEYS}
        pos = t * self.fps
        i = int(pos)
        if i >= len(self.frames) - 1:
            return dict(self.frames[-1])
        frac = pos - i
        a, b = self.frames[i], self.frames[i + 1]
        return {k: a[k] + (b[k] - a[k]) * frac for k in VISEME_KEYS}


def _to_mono_float(samples, sample_size_bits: int):
    arr = np.asarray(samples)
    if arr.ndim == 2:
        arr = arr.mean(axis=1)
    arr = arr.astype(np.float32)
    if np.issubdtype(np.asarray(samples).dtype, np.integer):
        arr /= float(2 ** (abs(sample_size_bits) - 1))
    return arr


def _vowel_weights(spec_db, freqs, settings: LipSyncSettings) -> Dict[str, float]:
    """用平滑后频谱的两个峰估计 F1/F2，再与五个元音原型做软匹配"""
    s = settings.formant_scale
    # F1：250~1000Hz 内能量最大的位置；F2：比 F1 高至少 350Hz、700~3000Hz 内的最大值
    m1 = (freqs >= 250 * s) & (freqs <= 1000 * s)
    if not m1.any():
        return {"aa": 1.0, "ih": 0.0, "ou": 0.0, "ee": 0.0, "oh": 0.0}
    i1 = np.argmax(np.where(m1, spec_db, -1e9))
    f1 = freqs[i1]
    m2 = (freqs >= max(700 * s, f1 + 350)) & (freqs <= 3000 * s)
    f2 = freqs[np.argmax(np.where(m2, spec_db, -1e9))] if m2.any() else 1400 * s

    scores = {}
    for k, (pf1, pf2) in VOWEL_FORMANTS.items():
        d1 = math.log(f1 / (pf1 * s))
        d2 = math.log(f2 / (pf2 * s))
        scores[k] = -(d1 * d1 * 1.6 + d2 * d2)   # F1 决定开口度，权重更高
    mx = max(scores.values())
    ex = {k: math.exp((v - mx) * settings.vowel_sharpness * 4) for k, v in scores.items()}
    tot = sum(ex.values()) or 1.0
    return {k: v / tot for k, v in ex.items()}


def analyze_samples(samples, sample_rate: int, sample_size_bits: int = 16,
                    settings: Optional[LipSyncSettings] = None) -> Optional[LipSyncTrack]:
    if np is None:
        return None
    settings = settings or LipSyncSettings()
    x = _to_mono_float(samples, sample_size_bits)
    if x.size == 0 or sample_rate <= 0:
        return None

    hop = max(1, int(sample_rate / settings.fps))
    win = hop * 2
    n_frames = int(math.ceil(x.size / hop))
    pad = np.zeros(n_frames * hop + win, dtype=np.float32)
    pad[:x.size] = x
    window = np.hanning(win).astype(np.float32)
    nfft = 1
    while nfft < win:
        nfft *= 2
    freqs = np.fft.rfftfreq(nfft, 1.0 / sample_rate)
    # 频谱平滑核宽度约 200Hz，抹掉基频谐波，留下共振峰包络
    k = max(3, int(200 / (sample_rate / nfft)) | 1)
    kernel = np.ones(k, dtype=np.float32) / k

    rms_db = np.empty(n_frames, dtype=np.float32)
    vowels: List[Dict[str, float]] = []
    for i in range(n_frames):
        frame = pad[i * hop: i * hop + win]
        rms = float(np.sqrt(np.mean(frame * frame)) + 1e-9)
        rms_db[i] = 20 * math.log10(rms)
        if settings.use_vowels and rms_db[i] > settings.noise_floor_db:
            spec = np.abs(np.fft.rfft(frame * window, nfft))
            spec_db = 20 * np.log10(np.convolve(spec, kernel, mode="same") + 1e-9)
            vowels.append(_vowel_weights(spec_db, freqs, settings))
        else:
            vowels.append({"aa": 1.0, "ih": 0.0, "ou": 0.0, "ee": 0.0, "oh": 0.0})

    # 自适应参考电平：有声帧的 95 分位作为"满张嘴"，不同 TTS 音量都能用
    voiced = rms_db[rms_db > settings.noise_floor_db]
    ref = float(np.percentile(voiced, 95)) if voiced.size else settings.noise_floor_db + settings.dynamic_range_db
    floor = max(settings.noise_floor_db, ref - settings.dynamic_range_db)
    span = max(6.0, ref - floor)

    dt = 1.0 / settings.fps
    a_att = 1 - math.exp(-dt / max(1e-3, settings.attack))
    a_rel = 1 - math.exp(-dt / max(1e-3, settings.release))
    open_v = 0.0
    smooth_vowel = {k2: 0.0 for k2 in VISEME_KEYS}
    a_vowel = 1 - math.exp(-dt / 0.05)

    frames: List[Dict[str, float]] = []
    for i in range(n_frames):
        target = (rms_db[i] - floor) / span
        target = min(1.0, max(0.0, target))
        if target > 0:
            target = settings.min_open + (1 - settings.min_open) * target
        # 感知上更自然：小音量时嘴张得快一些
        target = math.sqrt(target) * settings.gain
        a = a_att if target > open_v else a_rel
        open_v += (target - open_v) * a
        for k2 in VISEME_KEYS:
            smooth_vowel[k2] += (vowels[i][k2] - smooth_vowel[k2]) * a_vowel
        if settings.use_vowels:
            tot = sum(smooth_vowel.values()) or 1.0
            frames.append({k2: min(1.0, open_v * smooth_vowel[k2] / tot * VISEME_GAIN[k2])
                           for k2 in VISEME_KEYS})
        else:
            frames.append({"aa": min(1.0, open_v), "ih": 0.0, "ou": 0.0, "ee": 0.0, "oh": 0.0})
    return LipSyncTrack(fps=settings.fps, duration=x.size / sample_rate, frames=frames)


def analyze_pygame_sound(sound, settings: Optional[LipSyncSettings] = None) -> Optional[LipSyncTrack]:
    """从已加载的 pygame.mixer.Sound 计算口型轨道（需要 mixer 已初始化）"""
    if np is None:
        return None
    try:
        import pygame
        init = pygame.mixer.get_init()
        if not init:
            return None
        freq, size, _channels = init
        samples = pygame.sndarray.array(sound)
        return analyze_samples(samples, freq, size, settings)
    except Exception as e:
        logger.warning("[LipSync] 音频分析失败，退回能量模式: %s", e)
        return None
