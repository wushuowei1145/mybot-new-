# 新版控制台说明

两种模式，同一套切角 / 取景框 / 细描边的工业编辑风：

| 模式 | 底色 / 强调色 | 内容 |
|---|---|---|
| 陪伴（默认） | 纸白 `#F2F0EB`、墨黑字、信号黄 `#FFE100` | 左边大块人物舞台（Live2D 占位槽），右边对话 |
| 工作 | 烟黑 `#111110`、橙红 `#FF5A1F`、警戒斜纹 | 总览 / 统计 / 配置 / 插件 / 知识库 / 直播 / 游戏 / 日志；人物缩到右栏监视窗，右栏还能直接对话 |

切换方法：点顶栏中间的「陪伴 / 工作」页签，或者按 `Alt+1` / `Alt+2`。浏览器会记住上次用的模式。

## 启动

不用另外构建，跟原来一样启动机器人就行：

```bash
python main.py
```

浏览器打开 `http://127.0.0.1:8000/`，输入管理令牌登录，看到的就是新控制台。
旧版页面还留着，在 `http://127.0.0.1:8000/classic`（顶栏右上角「经典版」）。如果新版里没有某项细分表单，可以去旧版改。

文件都在 `static/console/`：

```
index.html          页面结构
console.css         样式（两种模式的颜色都在文件开头的变量里）
console.js          页面逻辑：对话、各面板、模式切换
avatar.js           人物舞台：加载模型 + 呼吸 / 眨眼 / 视线 / 口型 / 反应
avatar.config.js    ★ 人物参数，模型到位后主要改这个
models/             ★ 模型文件放这里
vendor/             （可选）离线运行库放这里
```

## 放模型

现在没有模型，人物区域显示的是「AVATAR SLOT」占位槽。占位槽上的眼线条、口型条、底部读数就是呼吸 / 眨眼 / 视线 / 口型状态机的实时输出，接上模型后这些值会直接写进模型参数。

1. 把整个模型文件夹放到 `static/console/models/<模型名>/`，里面应该有 `xxx.model3.json`、`xxx.moc3`、贴图文件夹，以及可能有的 `motions/`、`expressions/`、`physics3.json`。
2. 二选一：
   - 改 `avatar.config.js`：`model.url: '/static/console/models/<模型名>/<模型名>.model3.json'`
   - 或者改 `config/agents.yaml`（也能在工作模式的「配置」页改）：
     ```yaml
     live2d:
       enabled: true
       model_path: static/console/models/<模型名>/
       model_name: <模型名>      # 对应 <模型名>.model3.json
       scale: 1.0
       x_offset: 0
       y_offset: 0
     ```
     两边都填了的话以 `agents.yaml` 为准。
3. 刷新页面。如果路径写错，占位槽上会显示红色的报错和具体地址。

Cubism 3/4/5 的模型（`.model3.json`）可以直接用；老的 Cubism 2 模型（`.model.json`）也能用，`avatar.config.js` 里会自动换成旧的参数名。

## 运行库（要联网）

加载模型时会从网上下载 4 个脚本：PixiJS 6、pixi-live2d-display 0.4、Cubism Core（Live2D 官方地址）。地址在 `avatar.config.js` 的 `runtime` 里。
没有模型时什么都不下载。如果电脑上不了外网，或者 CDN 很慢，可以先把这几个文件下载到 `static/console/vendor/`，再把 `runtime` 里的地址改成 `/static/console/vendor/文件名`。
Cubism Core 按 Live2D 的许可只能从官方下载，所以仓库里没带。

## 需要调的参数（都在 avatar.config.js）

| 参数 | 作用 | 什么时候改 |
|---|---|---|
| `layout.scale` / `fitHeight` | 人物大小。`fitHeight` 是人物占舞台高度的比例，`scale` 在这个基础上再放大 | 想要贴得更近、只露上半身时，把 `scale` 调到 1.4~2 |
| `layout.offsetX` / `offsetY` | 位置偏移（像素） | 放大以后头被切掉，就把 `offsetY` 调大（往下移） |
| `layout.workScale` | 工作模式右栏小窗里的额外缩放 | 小窗里人物太大或太小 |
| `params` | 参数 ID（头部角度、眼睛开合、嘴巴等） | 模型用的是自己起的参数名时，照模型的 `cdi3.json` 或在 Cubism Viewer 里看到的名字改 |
| `breath` | 呼吸周期和幅度 | 想要更安静就把 `period` 调大、`bodySway` 调小 |
| `blink` | 眨眼间隔、速度、连眨两次的概率 | `custom: false` 表示用模型自带的眨眼 |
| `gaze` | 视线跟着鼠标转的角度和平滑度 | 转头太夸张就调小 `headRange`；觉得反应慢就调大 `smoothing` |
| `lipSync` | 没有 TTS 音频时按文字长度模拟口型 | 嘴动得太快或太慢就改 `charsPerSecond` |
| `states` | 对话状态（待机 / 输入中 / 思考 / 说话）分别播放哪个动作或表情 | 按模型实际有的动作组、表情名称填写 |
| `emotions` | 回复里出现哪些关键词时换哪个表情 | 同上 |
| `hitAreas` | 点头、点身体时播放的动作或表情 | 名称照 `model3.json` 里的 `HitAreas` 填 |

动作组、表情的名称写错或者模型里没有，会被直接跳过，不会报错。

## 给开发用的接口

`avatar.js` 提供了 `window.Avatar` 对象，以后接 TTS 或者 WebSocket 推送时可以直接调用：

- `Avatar.setMouthLevel(0~1)`：用真实音量驱动口型，传 `null` 改回模拟口型
- `Avatar.speak(text)` / `Avatar.setState('thinking')` / `Avatar.react('nod'|'poke'|'surprise')`
- `Avatar.lookAt(x, y)`：让人物看向某个方向，范围 -1 到 1，传 `null` 改回跟随鼠标
- `Avatar.model`：pixi-live2d-display 的模型对象，可以直接调用 `motion()`、`expression()`

## 注意

- 新控制台用的还是原来的接口和登录方式，后端只改了两处：`/` 现在打开新页面，旧页面挪到了 `/classic`。
- 「配置」页的表单是按 `agents.yaml` 的结构自动生成的，密钥一律显示成 `********`，不改动就保持原值。
- 用的都是系统字体：优先思源黑体 / Noto Sans SC，Windows 上英文用 Bahnschrift，没装的话会换成别的字体，版式不受影响。
