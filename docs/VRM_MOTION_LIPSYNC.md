# VRM 动作与口型：问题原因、改法与调参说明

本次改动涉及：`core/audio_lipsync.py`（新增）、`core/vmc_client.py`、`core/agent_manager.py`、
`core/web_server.py`、`core/auth.py`、`static/vrm_viewer.html`。

虚拟形象有两条输出链路，两条都改了：

| 链路 | 用途 | 入口 |
|---|---|---|
| A. VMC → Warudo / VSeeFace | 直播用的 3D 皮套 | `core/vmc_client.py`，由 `agent_manager` 驱动 |
| B. 浏览器 VRM 页面 | OBS 浏览器源 `/vrm`、调试页 `/vrm-viewer` | `static/vrm_viewer.html`，通过 `/ws/vmc` 接收事件 |

---

## 1. 为什么口型一直不行

| # | 问题 | 位置（旧代码） | 后果 |
|---|---|---|---|
| 1 | 播放 TTS 时每 0.1 秒发一个 `random.uniform(0.2, 0.8)` | `agent_manager._play_tts_with_energy` | 嘴的开合和声音没有任何关系，看起来就是在乱抖 |
| 2 | `VMCClient.set_mouth_open` → `set_viseme("aa")`，但 `_update_viseme` 只在 `_talking=True` 时才写入口型，而包装类从来没调用过 `set_talking` | `vmc_client.py` | **Warudo 的嘴实际上一直是闭着的**，随机值也没发出去 |
| 3 | `_flush` 跳过 0 值（“减少数据量”） | `vmc_client.py` | 接收端会保留最后一次收到的值：嘴、表情、眨眼一旦出现就收不回来，表现为“嘴卡着张开”“表情不消失” |
| 4 | 每个口型把所有别名（`A`、`aa`、`あ`、`ア`）都发一遍 | `VISEMES`/`EXPRESSIONS` | 模型如果同时有 VRM 预设和 MMD 形态键，同一个口型会叠加两次，嘴型夸张变形；每帧上百条消息 |
| 5 | `_flush` 强制把 `Neutral` 设为 1 | `vmc_client.py` | 和其他表情同时生效，部分模型会出现表情混合异常 |
| 6 | 网页 `/vrm` 用的是 three-vrm 0.x 的 `blendShapeProxy`，但引入的是 three-vrm 2.x | `web_server.py` 内嵌页面 | 网页里的表情、眨眼、口型**全部无效**；也没调用 `vrm.update()`，表情和头发物理都不刷新 |
| 7 | 服务端从未把口型发给网页 | — | 网页模型说话时嘴不动 |

## 2. 为什么动作适配不行

| # | 问题 | 后果 |
|---|---|---|
| 1 | `static/vrm/` 里的 6 个 `.vrma` 动作**从来没被任何代码加载**；`play_animation` 工具只是改了内存里的 `avatar_state`，网页不读这个状态；`{{anim:xx}}` 指令是空实现 | AI 说“跳个舞”，什么都不会发生 |
| 2 | `/vrm-viewer` 使用了未导入的 `THREE.GLTFLoader` | 页面直接报错，模型都加载不出来 |
| 3 | 网页收到 VMC 骨骼数据后直接写原始骨骼的 `position` 和 `quaternion`，没有做坐标系转换（Unity 左手系 → three.js 右手系），骨骼名大小写也不匹配（`Hips` 与 `hips`） | 动捕数据要么不生效，要么把模型扭坏、骨骼被拉到原点 |
| 4 | 手势把 `(0.3, 0.8, 0.0)` 这种数直接当四元数的 x/y/z、w 固定为 1 发给 Warudo | 不是角度也没有归一化，手臂会扭成奇怪的角度 |
| 5 | 呼吸、待机通过给 `Chest`、`Head`、`Shoulder` 发**位置** `(0, 0.003, 0)` 实现 | VMC 的 Bone/Pos 位置是骨骼的局部位置，发接近 0 的值等于把骨骼拽到父骨骼原点，接收端若采用位置就会严重变形；并且和 Warudo 自带的待机动画互相争抢，出现抽搐 |
| 6 | 手势结束后直接停止发送 | 手臂停在最后一帧，或者瞬间跳回 T-Pose |
| 7 | 网页手动 `rotation.y = Math.PI` 转身 | 只适用于 VRM0 模型，VRM1 模型会背对镜头 |
| 8 | 控制台用 `parseInt` 保存 `x_offset/y_offset`（单位是米） | 只能填整数米，偏移没法微调 |

## 3. 改法

### 3.1 口型（基于音频）
- 新增 `core/audio_lipsync.py`：TTS 音频解码后按 60 帧/秒分析：
  - 响度（dBFS）经过噪声门限和**自适应参考电平**（有声帧的 95 分位）换算成张嘴程度，不同 TTS 音量都能用；
  - 用平滑后频谱的两个峰估计共振峰 F1/F2，与 a/i/u/e/o 原型做软匹配，得到 `aa/ih/ou/ee/oh` 混合权重；
  - 张嘴采用“快开慢合”平滑（attack 35ms / release 90ms），不抖动。
- `_play_tts_with_energy`：先分析（在线程里跑，不卡事件循环），再播放；播放期间按 `perf_counter` 播放时钟逐帧取值，并扣除声卡输出延迟 `audio_latency`，保证嘴和声音对齐。同时以 30 帧/秒推送给网页。播放结束或出错时一定会闭嘴。
- 没装 numpy 等原因导致分析失败时，退回按音节节奏的规则开合，不再是随机值。

### 3.2 VMC 发送端（`EnhancedVMCClient` 重写）
- 所有形态键按逻辑名维护目标值，**每帧做与帧率无关的指数平滑**，表情交叉淡入淡出，保持 `expression_hold` 秒后自动回到中性。
- **发送变化的值，包括 0**，并且每秒全量刷新一次，解决“卡住”。
- 按 `vmc.blendshape_style` 只发一套名字：`vrm0`（默认，VMC 协议标准的 `A/I/U/E/O/Joy/Angry/Sorrow/Fun/Blink`）、`vrm1`（`aa/ih/.../happy`），或 `all`（旧行为）。扩展表情（excited、love 等）映射到最接近的标准表情。
- 不再强制 Neutral。眨眼采用快闭慢睁、偶尔连眨，笑眼表情时自动削弱眨眼。
- 去掉 agent_manager 里重复的眨眼循环，避免一次眨两下。
- 骨骼默认**不发送**（`vmc.send_bones: false`），由 Warudo 自己的待机动画负责身体。需要时打开后：手势改为“相对 T-Pose 的欧拉角（度）”并转成归一化四元数；有自然站立姿势（双臂放下）；手势有持续时间，结束后平滑回到站姿；呼吸和待机改为旋转，不再改位置。

### 3.3 浏览器 VRM 页面（重写 `static/vrm_viewer.html`，`/vrm` 和 `/vrm-viewer` 共用）
- 升级到 three.js 0.169 + three-vrm 3.x + three-vrm-animation 3.x，使用正确的 API（`expressionManager`、`getNormalizedBoneNode`、每帧 `vrm.update(dt)`）。
- `.vrma` 用 `createVRMAnimationClip` 加载，它会按当前模型的骨骼比例和 Hips 高度**做重定向**；用 `AnimationMixer` 交叉淡入淡出。默认循环播放 `idle`，一次性动作播完自动回到 idle。没有 idle 文件时使用程序化待机（手臂放下、呼吸、轻微摇头）。
- 动作 ID 与文件的对应关系由 `/api/avatar/animations` 提供，可在配置中修改；`play_animation` 工具、`/api/avatar/control`、AI 回复里的 `{{anim:xx}}` 都会推送到页面。
- VMC 动捕数据：骨骼名转小驼峰，Unity→three 坐标转换，写入归一化骨骼（只有 Hips 使用位置）；VRM0 表情名映射到 VRM1。收到动捕数据时暂停动作播放，避免两者冲突。
- `/vrm` 默认透明背景、视线看镜头（适合 OBS）；`/vrm-viewer` 带调试面板：动作按钮、表情按钮、“口型测试”。

## 4. 配置项（`config/agents.yaml`，全部可选）

```yaml
vmc:
  enabled: true
  ip: "127.0.0.1"
  port: 39539
  blendshape_style: vrm0     # vrm0 | vrm1 | all。Warudo/VSeeFace 用 vrm0；嘴不动时试 vrm1
  send_bones: false          # 是否由本程序发送头/身体/手臂骨骼。一般保持 false
  auto_blink: true
  idle_motion: true          # 仅 send_bones: true 时有效
  breathing: true            # 同上
  expression_hold: 4.0       # 表情保持秒数，之后回到中性；0 表示一直保持
  stream_hz: 60
  # gesture_overrides:       # 手势角度微调（度，Unity 欧拉角，相对 T-Pose）
  #   wave_right: {RightUpperArm: [0, -10, 25], RightLowerArm: [0, -20, 95]}

lipsync:
  audio_latency: 0.06        # 声卡输出延迟（秒）。嘴比声音快就调大，慢就调小
  gain: 1.0                  # 整体张嘴幅度
  min_open: 0.0              # 小声时也至少张这么多（0.1~0.2 可让轻声更明显）
  noise_floor_db: -45        # 静音门限，背景噪音大的 TTS 调高到 -40
  dynamic_range_db: 30       # 从门限到“完全张嘴”的范围，越小嘴张得越大
  attack: 0.035              # 张嘴速度（秒）
  release: 0.09              # 闭嘴速度（秒），嘴“粘”就调小
  use_vowels: true           # false = 只用 A 口型（最稳妥）
  formant_scale: 1.0         # 男声 0.85，女声 1.0，童声 1.15
  vowel_sharpness: 6.0       # 元音判定的果断程度
  push_to_web: true          # 同时驱动网页 VRM

vrm:
  enabled: true
  model_path: static/vrm/Chocolat.vrm
  scale: 1.0
  x_offset: 0.0
  y_offset: 0.0              # 单位：米，可以填小数
  crossfade: 0.4             # 动作切换过渡秒数
  idle_animation: idle
  animations:                # 动作 ID → 文件。与 play_animation 工具的 enum 对应
    idle:   {file: static/vrm/idle_loop.vrma, loop: true}
    greet:  {file: static/vrm/1.vrma, loop: false}
    # dance1 / dance2 / kami / doodle 已有默认映射，见 web_server.DEFAULT_ANIMATIONS
```

## 5. 需要你自己确认 / 调试的地方

1. **模型要有口型表情**：VRM 模型需要 A/I/U/E/O（VRM1 为 aa/ih/ou/ee/oh）五个预设。打开 `/vrm-viewer`，浏览器控制台会提示缺了哪些；按“口型测试”应看到依次做出五个口型。
2. **Warudo 设置**：在 Warudo 的 VMC Receiver 中确认端口为 39539，并确认 BlendShape 映射能识别 `A/I/U/E/O/Joy/...`。如果收到了数据但嘴不动，把 `blendshape_style` 改成 `vrm1` 再试。不要让 Warudo 的其他口型来源（麦克风口型同步）同时启用，否则会互相覆盖。
3. **口型与声音的同步**：用 `lipsync.audio_latency` 微调。声卡或蓝牙耳机的延迟差别很大，蓝牙可能需要 0.15~0.25。
4. **`greet` 对应的 `1.vrma` 是按文件名猜的**，dance1/dance2 也是按文件名对应的。请在 `/vrm-viewer` 点各个按钮确认，不对就在 `vrm.animations` 里改。
5. **`send_bones: true` 时的手势角度是按标准 VRM 比例估算的**，不同模型肩宽、手臂长度不同，可能需要用 `gesture_overrides` 微调。并且需要 Warudo 那边没有别的动作源控制手臂。默认关闭。
6. **网页依赖 jsdelivr CDN**（three.js 和 three-vrm）。离线直播的话，需要把这几个库下载到 `static/` 并改 `vrm_viewer.html` 顶部的 importmap。
7. 本次改动只做了代码层面的检查，没有实际运行，请按上面几条实测一遍。
8. `.vrma` 舞蹈动作和 VRM 模型的授权请自行确认（见上次审查报告）。
