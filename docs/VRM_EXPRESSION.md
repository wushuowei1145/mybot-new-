# 表情切换：问题原因、改法与调参说明

本次涉及：`core/expression.py`（新增）、`core/agent_manager.py`、`core/vmc_client.py`、
`core/web_server.py`、`static/vrm_viewer.html`。动作和口型部分见 `VRM_MOTION_LIPSYNC.md`。

## 1. 表情原来是怎么走的

```
AI 回复（完整文本）
  ├─ 有 {{expr:xxx}} → 逐个立即调用 _vmc_set_expression
  └─ 没有 → _detect_emotion 关键词（第一个命中即返回）
        ↓
  VMCClient.set_expression → Warudo；_push_avatar → 网页
  4 秒后自动回到 neutral
```

## 2. 效果不好的原因

| # | 问题 | 后果 |
|---|---|---|
| 1 | **从没告诉 AI 有 `{{expr:..}}` 这个语法**（人设里没写，代码也没注入） | 实际上几乎全靠关键词兜底 |
| 2 | 关键词兜底“第一个命中就返回”，而且用的是单字：`气`、`笑`、`烦`、`哼` | “今天**天气**不错”→ 生气；“**可笑**”→ 开心；傲娇人设常说的“哼~”→ 生气；“不开心”→ 开心 |
| 3 | 一条回复里有多个 `{{expr}}` 时，在同一瞬间依次设置 | 只有最后一个生效，“先惊讶再开心”变成直接开心 |
| 4 | 表情在**文字生成完的瞬间**切换，而语音要排队、合成，几秒后才开始念 | 表情比说话早；长句子说到一半，4 秒保持时间就到了，表情回到中性 |
| 5 | 流式路径（B 站直播用的就是它）把带标签的原文送进 TTS、发成弹幕 | 会把 “expr happy” **念出来**，弹幕里也会出现 `{{expr:happy}}` |
| 6 | 非流式路径只在 `self.vmc` 存在时才做情绪兜底 | 只开网页 VRM、不连 Warudo 时，表情永远不变 |
| 7 | 不认识的表情名（AI 写了 `smile`、`shy`、`开心`）一律落回 neutral | 正在显示的表情被硬切掉 |
| 8 | 说话时表情保持满强度，和 A/I/U/E/O 口型叠加 | VRM0 的 Joy/Angry/Sorrow 大多自带嘴型，叠加后嘴被拉变形 |
| 9 | 网页上 VRM1 模型的表情如果设了 `overrideMouth: block` | 开心着说话时，口型被完全屏蔽，嘴不动 |
| 10 | 网页直接 `setValue('surprised')` | VRM0 模型的“惊讶”一般是自定义的 `Surprised`，名字对不上，**惊讶从来不生效**；对不上时还会把当前表情清掉 |
| 11 | VMC 端：VRM0 没有标准的 Surprised 预设，又没有办法改名 | Warudo 里惊讶也不生效 |
| 12 | `all` 模式下 relaxed 的别名里有“开心” | 放松表情会被发到模型的“开心”形态键上 |
| 13 | `/api/avatar/control` 的表情只改网页，不发 Warudo | 两边表情不一致 |

另外，`set_expression` 每次都先把所有表情目标清零再设新目标（上一版改造已是如此），所以连续切换时**不会叠加，也不会卡住**；网页端这次也统一成了同样的逻辑。

## 3. 改法

1. **告诉 AI 怎么用表情**：开了 VMC 或 VRM 时，自动在主 AI 人设后追加一段说明（`{{expr:名称}}` / `{{expr:名称:强度}}`，限定 6 个标准名字，一条回复最多 3 个）。人设里已经写了 `{{expr:` 的不会重复追加；可以用 `expression.prompt_hint: false` 关闭。
2. **按段落切换，并和语音同步**（`core/expression.py` 的 `split_by_expression`）：回复按标签切成段，每段和它的表情一起进入 TTS 队列，**开始念这一段时才切表情**。没开 TTS 时立即切到第一段的表情。
3. **说话期间不回落**：回落时间改为 max(设置后 `hold` 秒, 说话结束后 `tail` 秒)。回落比切入慢（淡出约 0.3~0.5 秒），更自然。
4. **说话时压低表情强度**（默认压到 70%），避免和口型叠加把嘴拉坏。网页端还会把 VRM1 表情的 `overrideMouth: block` 放宽为 `blend`。
5. **关键词兜底改成打分**：用多字词加权，越靠近句尾、后面带感叹号，权重越高；能识别“不开心”这类否定；“讨厌啦”“哼~”算作害羞，不算生气。分数不够或两种情绪接近时**不切换**（第一句回到中性，后面的句子保持当前表情）。
6. **名字规范化**：`joy/smile/开心/shy/害羞` 等都映射到标准名。不认识的名字直接忽略，不再强制回到中性。
7. **流式路径**：给用户和弹幕的文字实时去掉 `{{expr}}`/`{{anim}}` 标签（标签被拆在两个 chunk 里也能处理）。切句时如果标签还没收完整，会等它收完，不会把半个标签送进 TTS。
8. **名字映射可配置**：VMC 端可用 `vmc.expression_names`，网页端可用 `vrm.expression_names`，把逻辑名对到模型里的实际名字。网页还会在模型里大小写不敏感地自动查找（`surprised/Surprised/surprise/shock…`），找不到的表情会忽略，不会清掉当前表情。
9. 只开网页 VRM 也会做情绪识别；`/api/avatar/control` 的表情会同时发给 Warudo 和网页。

## 4. 配置项（`config/agents.yaml`，全部可选）

```yaml
expression:
  prompt_hint: true          # 自动告诉主 AI 使用 {{expr:..}}
  hold: 4.0                  # 网页端：表情最短保持秒数
  tail: 1.5                  # 网页端：说完话后再保持几秒

vmc:
  expression_hold: 4.0       # Warudo 端：表情最短保持秒数（0 = 一直保持）
  expression_tail: 1.5       # Warudo 端：说完话后再保持几秒
  talking_expression_scale: 0.7   # 说话时表情强度比例；嘴还是变形就调到 0.5，表情太淡就调到 0.85
  expression_weights:        # 各表情强度上限（模型的生气太凶时很有用）
    angry: 0.7
  expression_names:          # 逻辑名 → Warudo 收到的形态键名（可写列表）
    surprised: Surprised
    # happy: [Joy, Smile]

vrm:
  talking_expression_scale: 0.7
  relax_expression_overrides: true   # 把 VRM1 表情的 overrideMouth: block 放宽为 blend
  expression_names:
    surprised: Surprised
```

## 5. 需要你实测确认的地方

1. **AI 会不会用标签**：看日志里的回复原文是否出现 `{{expr:...}}`。人设里如果已经写过别的表情格式，请统一成 `{{expr:名称}}`。如果 AI 加得太频繁，在人设里补一句“只在情绪明显变化时加”。
2. **惊讶表情**：打开 `/vrm-viewer`，看浏览器控制台有没有“模型没有这些表情”的提示，有的话按模型里的实际名字填 `vrm.expression_names`。Warudo 那边用 `vmc.expression_names.surprised` 填模型里的名字。
3. **说话时的嘴型**：开心或生气时说话，如果嘴还是变形，就把 `talking_expression_scale` 调小；如果表情变化看不出来，就调大。
4. **Warudo**：确认 Warudo 自己没有别的表情来源（例如面捕、表情热键）在同时驱动同一批形态键，否则会互相覆盖。
5. **关键词识别**偏保守：识别不出时宁可保持当前表情。想更活泼的话，靠 AI 标签比改关键词更可靠。
6. 本次只做了语法层面的检查，没有实际运行。
