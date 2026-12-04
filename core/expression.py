"""
表情选择：解析 AI 回复里的 {{expr:xxx}} 标签、按句子切分、关键词兜底识别情绪。

旧逻辑的问题（详见 docs/VRM_EXPRESSION.md）：
- 一条回复里多个 {{expr}} 会在同一瞬间依次设置，只有最后一个生效；
- 表情在文字生成完就切换，而语音要排队几秒后才开始播，表情和说话对不上；
- 流式路径会把 {{expr:happy}} 原样送进 TTS 念出来、原样发成 B 站弹幕；
- 关键词兜底是“第一个命中就返回”：“天气”里的“气”→ 生气、“可笑”→ 开心、“不开心”→ 开心。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

# 逻辑表情名（与 vmc_client.EXPRESSIONS 的键一致）
BASIC = ("neutral", "happy", "angry", "sad", "relaxed", "surprised")

# 各种写法 → 逻辑名。AI 常写 joy / smile / 开心 / VRM0 预设名等
SYNONYMS = {
    "neutral": "neutral", "normal": "neutral", "calm": "neutral", "default": "neutral", "平静": "neutral", "默认": "neutral",
    "happy": "happy", "joy": "happy", "smile": "happy", "laugh": "happy", "开心": "happy", "高兴": "happy", "笑": "happy",
    "angry": "angry", "mad": "angry", "生气": "angry", "愤怒": "angry",
    "sad": "sad", "sorrow": "sad", "cry": "sad", "难过": "sad", "伤心": "sad", "哭": "sad",
    "relaxed": "relaxed", "fun": "relaxed", "relax": "relaxed", "放松": "relaxed", "温柔": "relaxed",
    "surprised": "surprised", "surprise": "surprised", "shock": "surprised", "wow": "surprised", "惊讶": "surprised", "吃惊": "surprised",
    # 扩展表情：交给 vmc_client / 网页按模型能力回落
    "excited": "excited", "兴奋": "excited", "confused": "confused", "困惑": "confused",
    "embarrassed": "embarrassed", "shy": "embarrassed", "blush": "embarrassed", "害羞": "embarrassed",
    "proud": "proud", "得意": "proud", "sleepy": "sleepy", "困": "sleepy",
    "love": "love", "喜欢": "love", "playful": "playful", "调皮": "playful",
    "disgusted": "disgusted", "厌恶": "disgusted", "fearful": "fearful", "害怕": "fearful",
    "determined": "determined", "认真": "determined",
}

TAG_RE = re.compile(r"\{\{\s*expr\s*[:：]\s*([^}:：]+?)\s*(?:[:：]\s*([0-9.]+)\s*)?\}\}", re.I)
ANY_TAG_RE = re.compile(r"\{\{\s*(?:expr|anim)\s*[:：][^}]*\}\}", re.I)
SENTENCE_RE = re.compile(r"[^。！？!?…\n~～]*[。！？!?…\n~～]+|[^。！？!?…\n~～]+$")


def normalize(name: str) -> Optional[str]:
    """把 AI 写的表情名规范成逻辑名；不认识返回 None（不切换，而不是强行回中性）"""
    if not name:
        return None
    key = str(name).strip().lower()
    return SYNONYMS.get(key) or SYNONYMS.get(str(name).strip())


def strip_tags(text: str) -> str:
    return ANY_TAG_RE.sub("", text or "")


@dataclass
class Segment:
    text: str                     # 已去掉标签的文本
    expression: Optional[str]     # 该段开始时要切换到的表情（None 表示保持）
    intensity: float = 1.0


def split_by_expression(text: str) -> Tuple[List[Segment], bool]:
    """
    按 {{expr}} 标签把回复切成若干段：每段从标签处开始使用该表情。
    返回 (段列表, 是否有显式标签)。没有标签时返回一个 expression=None 的整段。
    """
    text = text or ""
    matches = list(TAG_RE.finditer(text))
    if not matches:
        return [Segment(strip_tags(text), None)], False
    segs: List[Segment] = []
    head = strip_tags(text[:matches[0].start()])
    if head.strip():
        segs.append(Segment(head, None))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = strip_tags(text[m.end():end])
        expr = normalize(m.group(1))
        try:
            inten = max(0.0, min(1.0, float(m.group(2)))) if m.group(2) else 1.0
        except ValueError:
            inten = 1.0
        if segs and not body.strip():
            # 标签后没有文字（例如句末的标签）：作用于前一段
            if expr:
                segs[-1].expression, segs[-1].intensity = expr, inten
            continue
        segs.append(Segment(body, expr, inten))
    # 合并相邻同表情段，减少 TTS 切段
    merged: List[Segment] = []
    for s in segs:
        if merged and (s.expression is None or (s.expression == merged[-1].expression
                                                 and s.intensity == merged[-1].intensity)):
            merged[-1].text += s.text
        else:
            merged.append(s)
    return merged, True


# ---------- 关键词兜底 ----------
# (词, 分值)。分值越高越确定；单字词只给低分，避免“天气”“空气”被当成生气
_KEYWORDS = {
    "happy": [("哈哈", 2), ("嘻嘻", 2), ("嘿嘿", 1.5), ("开心", 2), ("高兴", 2), ("太好了", 2), ("好棒", 2),
              ("耶", 1), ("喜欢", 1), ("谢谢", 0.8), ("笑死", 1.5), ("♪", 1), ("✨", 0.8), ("^_^", 2), ("(*^", 2),
              ("～", 0.3), ("~", 0.3), ("喵~", 0.6)],
    "angry": [("生气", 2.5), ("可恶", 2), ("气死", 2.5), ("讨厌", 1.5), ("哼", 1), ("烦死", 2), ("闭嘴", 2),
              ("过分", 1.5), ("笨蛋", 1), ("不许", 1)],
    "sad": [("呜呜", 2.5), ("难过", 2), ("伤心", 2), ("哭", 1.5), ("可惜", 1), ("遗憾", 1.5), ("对不起", 1),
            ("抱歉", 0.8), ("唉", 1), ("委屈", 2), ("寂寞", 1.5)],
    "surprised": [("哇", 1.5), ("天哪", 2), ("天啊", 2), ("真的吗", 2), ("居然", 1.5), ("竟然", 1.5),
                  ("吓", 1.5), ("诶？", 1.5), ("欸", 1), ("什么？", 1.5), ("！？", 2), ("?!", 2)],
    "relaxed": [("放松", 1.5), ("舒服", 1.5), ("慢慢来", 1.5), ("没关系", 1.5), ("别担心", 1.5), ("晚安", 1.5),
                ("辛苦了", 1.5)],
    "embarrassed": [("害羞", 2.5), ("脸红", 2.5), ("才不是", 2), ("才没有", 2), ("讨厌啦", 2)],
}
# 词前出现这些字时视为否定：“不开心”“没生气”
_NEGATIONS = ("不", "没", "别", "不太", "没有", "并不")
# 否定后的反转：不开心→难过；没生气→不变
_NEGATED_TO = {"happy": "sad"}


def detect(text: str, threshold: float = 1.5) -> Tuple[Optional[str], float]:
    """
    关键词打分识别情绪。返回 (逻辑表情, 强度 0.4~1.0)。
    分数不够时返回 (None, 0)：保持当前表情或回到中性，而不是乱切。
    越靠后的句子权重越高（结尾通常是情绪落点），感叹号加分。
    """
    text = strip_tags(text or "")
    if not text.strip():
        return None, 0.0
    scores = {k: 0.0 for k in _KEYWORDS}
    n = len(text)
    for emo, words in _KEYWORDS.items():
        for w, base in words:
            start = 0
            while True:
                i = text.find(w, start)
                if i < 0:
                    break
                start = i + len(w)
                pre = text[max(0, i - 2):i]
                negated = any(pre.endswith(neg) for neg in _NEGATIONS)
                # “讨厌啦”“哼~”这类口癖在 embarrassed 里已单独计分，这里不重复给 angry
                if emo == "angry" and w in ("讨厌", "哼") and text[start:start + 1] in ("啦", "~", "～", "♪"):
                    continue
                pos_w = 0.7 + 0.6 * (i / max(1, n))          # 0.7(开头)~1.3(结尾)
                tail = text[start:start + 3]
                bang = 1.3 if ("！" in tail or "!" in tail) else 1.0
                s = base * pos_w * bang
                if negated:
                    tgt = _NEGATED_TO.get(emo)
                    if tgt:
                        scores[tgt] += s * 0.8
                    continue
                scores[emo] += s
    emo, best = max(scores.items(), key=lambda kv: kv[1])
    if best < threshold:
        return None, 0.0
    second = sorted(scores.values())[-2]
    if best - second < 0.5:     # 两种情绪势均力敌（例如“哈哈 可惜”）时不切换
        return None, 0.0
    intensity = max(0.4, min(1.0, 0.35 + best / 6.0))
    return emo, intensity


class StreamTagFilter:
    """
    流式输出时把 {{expr:..}} / {{anim:..}} 从文字里去掉（标签可能被拆在多个 chunk 中）。
    feed() 返回可以安全输出的文本；flush() 返回剩余文本。
    """

    def __init__(self):
        self._buf = ""

    def feed(self, chunk: str) -> str:
        self._buf += chunk or ""
        out = ""
        while True:
            i = self._buf.find("{{")
            if i < 0:
                # 末尾单个 "{" 可能是标签开头，先留着
                if self._buf.endswith("{"):
                    out += self._buf[:-1]
                    self._buf = "{"
                else:
                    out += self._buf
                    self._buf = ""
                return out
            j = self._buf.find("}}", i)
            if j < 0:
                out += self._buf[:i]
                self._buf = self._buf[i:]
                if len(self._buf) > 64:      # 不是标签，放行
                    out += self._buf
                    self._buf = ""
                return out
            tag = self._buf[i:j + 2]
            out += self._buf[:i] + ("" if ANY_TAG_RE.fullmatch(tag) else tag)
            self._buf = self._buf[j + 2:]

    def flush(self) -> str:
        rest, self._buf = self._buf, ""
        return strip_tags(rest)


PROMPT_HINT = (
    "\n\n【表情指令】你有一个虚拟形象。可以在句子开头插入表情标签控制她的表情，"
    "格式 {{expr:名称}} 或 {{expr:名称:强度0~1}}，名称只能是 neutral、happy、angry、sad、relaxed、surprised 之一。"
    "情绪变化时再加，不要每句都加，一条回复最多 3 个。标签不会被念出来，也不会显示给用户。"
    "例：{{expr:surprised}}诶？真的吗！{{expr:happy:0.8}}那太好了~"
)
