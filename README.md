# MyBot - 多平台AI机器人框架

一个强大的、可扩展的AI机器人框架，支持多平台接入、插件系统和AI对话功能。

## 🌟 核心特性

- **多平台支持**：QQ (OneBot)、B站直播、Minecraft、命令行
- **插件系统**：热插拔、配置管理、存储支持
- **AI对话**：支持多种大模型（DeepSeek、OpenAI、通义千问等）
- **虚拟形象**：Live2D 和 VRM 3D 皮套支持
- **语音功能**：TTS 语音合成、STT 语音识别
- **知识库**：向量检索、语义搜索
- **Web控制台**：实时监控、配置管理、日志查看

## 📦 快速开始

### 环境要求
- Python 3.9+
- Node.js (Minecraft 桥接器)

### 安装步骤

```bash
# 1. 安装 Python 依赖
pip install -r requirements.txt

# 2. 可选：提前复制配置模板（首次启动也会自动创建，不覆盖已有配置）
cp config/agents.yaml.example config/agents.yaml

# 3. 配置 LLM API Key
# 创建 config/.env 文件，写入 MYBOT_LLM_API_KEY=你的密钥

# 4. 启动
python main.py
```

模板默认只启用本机控制台和 Web 管理界面。QQ、B站、Minecraft、语音和虚拟形象按需配置后启用。
无需 API Key 也可以打开控制台；AI 对话需要配置有效密钥。

离线回归测试：`python -m unittest discover -s tests -v`（无需平台服务或 LLM API Key）。

## 🏗️ 架构说明

### 目录结构
```
mybot/
├── core/              # 核心模块
│   ├── bot.py         # 主机器人管理
│   ├── adapter.py     # 适配器基类
│   ├── event.py       # 事件系统
│   ├── plugin_manager.py  # 插件管理
│   └── agent_manager.py   # AI代理管理
├── adapters/          # 平台适配器
│   ├── onebot_adapter.py
│   ├── bilibili_live_adapter.py
│   └── minecraft_player_adapter.py
├── plugins/           # 插件目录
│   ├── agent_plugin.py    # AI对话主插件
│   ├── ping.py            # 示例插件
│   └── admin_plugin.py    # 管理功能
├── config/            # 配置文件
│   ├── agents.yaml    # 主配置
│   └── .env           # 环境变量
└── static/            # 静态资源
```

### 核心概念

#### 1. 适配器 (Adapter)
负责连接不同平台（QQ、B站、Minecraft等），将外部消息转换为统一的事件。

#### 2. 事件 (Event)
所有平台消息的统一表示，包含消息类型、来源、内容等信息。

#### 3. 插件 (Plugin)
实现具体业务逻辑，可以监听事件、处理命令、保存数据。

#### 4. Agent
AI对话管理器，处理LLM调用、工具链、表情控制等。

## 🔧 配置指南

### LLM配置
```yaml
llm_provider: "deepseek"  # deepseek, openai, qwen, custom
llm_api_key: "sk-xxx"
llm_main_model: "deepseek-chat"
llm_sub_model: "deepseek-reasoner"
```

### 平台配置
```yaml
adapters:
  onebot_ws_url: "ws://127.0.0.1:6700"  # NapCat

bilibili_live:
  room_id: "1234567"
  cookie: "SESSDATA=xxx;buvid3=xxx"
  uid: "1234567"

minecraft:
  enabled: true
  proactive: true  # 主动发言
```

### 虚拟形象配置
```yaml
vrm:
  enabled: true
  model_path: "static/vrm/Chocolat.vrm"
  scale: 1.0

vmc:
  enabled: true
  ip: "127.0.0.1"
  port: 39539  # Warudo 端口

avatar:
  enabled: true  # 启用新版情绪/手势系统，首条回复时初始化
  vmc_ip: "127.0.0.1"
  vmc_port: 39539
```

## 🎮 使用场景

### 1. QQ机器人
- 配置 OneBot 适配器
- 与好友/群聊对话
- AI自动回复、工具调用

### 2. B站直播助手
- 监听弹幕互动
- AI实时回复
- 驱动虚拟形象表情

### 3. Minecraft AI玩家
- 连接服务器
- 与真实玩家对话
- 主动生成行为

### 4. 虚拟主播
- VRM/Live2D 皮套
- TTS语音输出
- Warudo表情同步

## 📚 插件开发

### 基础插件模板
```python
"""
my_plugin 插件
这是一个简单的示例插件
"""
__storage_name__ = "my_plugin"
__default_config__ = {"enable": True}

from core.event import BaseEvent, GroupMessageEvent

async def handle_event(event: BaseEvent, plugin=None):
    if not event.type.value.startswith("message"):
        return
    if not plugin.config.get("enable"):
        return
    
    # 处理消息
    msg = event.message
    if "你好" in msg:
        await reply(event, "你好喵~")

async def reply(event, text):
    """辅助函数：发送回复"""
    target = f"group_{event.group_id}" if isinstance(event, GroupMessageEvent) else f"private_{event.user_id}"
    await event.adapter.send_message(target, text)

__commands__ = {
    "/test": lambda e, a: reply(e, "插件工作正常！")
}
```

### 插件能力

- **事件监听**：`handle_event(event, plugin)`
- **命令处理**：`__commands__ = {"/cmd": handler}`
- **数据存储**：`plugin.storage.set/get()`
- **用户会话**：`plugin.session.set/get()`
- **定时任务**：`async def schedule(plugin)`
- **配置管理**：`plugin.config`, `__config_schema__`

## 🌐 Web控制台

启动后访问 `http://127.0.0.1:8000`

### FIELD 控制台

- 黑灰与明黄色的工业 HUD，带立体模块按钮、环形人物展示区，以及桌面和手机布局。
- 中央直接预览 `vrm.model_path` 指向的本地 VRM 人物，支持拖动旋转、滚轮缩放、复位视角和自动旋转；人物设置可从首页快捷入口打开。
- Three.js 与 VRM 加载器随静态资源提供，无需外部 CDN。独立展示页仍为 `/vrm-viewer`，`?embed=1` 可使用透明背景。
- 保留原有功能页，配置支持搜索与折叠；聊天支持 Enter 发送、Shift + Enter 换行，操作结果使用页面内提示。

### 工作模式

新增独立的「工作模式」页面，只有在此提交的任务才使用 agent harness：规划目标、执行工具、检查文件、复核结果并生成汇报。普通聊天保持现有处理流程。

主 AI（`llm_main_model` / `main_persona`）负责聊天，子 AI（`llm_sub_model` / `sub_persona`）负责工作模式的规划、执行与复核。子模型未配置时不会回退到主模型。工作模式支持任务记录、取消、受限文件工作区与产物下载；配置与边界见 [工作模式文档](docs/WORK_MODE.md)。

### 登录与访问范围
- 控制台默认**只监听本机** `127.0.0.1:8000`。需要让局域网其他设备访问时，在 `config/.env` 写 `MYBOT_WEB_HOST=0.0.0.0`（或局域网 IP），也可在 `agents.yaml` 里配置 `web: {host: ..., port: ...}`。不要把端口映射到公网。
- 所有接口都需要**管理令牌**。令牌保存在 `config/.env` 的 `MYBOT_ADMIN_TOKEN`（没配置时首次启动会自动生成并写入），启动日志会打印一条 `http://127.0.0.1:8000/?token=...` 的登录地址，打开一次即可，浏览器会记住登录状态 30 天；也可以访问 `/login` 手动输入令牌，`/logout` 退出。
- 脚本调用 API 时在请求头带 `X-MyBot-Token: <令牌>`。
- VRM 预览页（`/vrm`、`/vrm-viewer`）、动捕数据流 `/ws/vmc`、`/static/` 静态文件无需登录，方便 OBS 浏览器源直接使用；OBS 里如需打开其它页面，用带 `?token=` 的地址打开一次即可。
- 本机运行的 Minecraft Node 桥接连接 `/ws/minecraft` 不需要令牌。
- `GET /api/config` 返回的密钥类字段（API Key、Cookie、推流密钥等）显示为 `********`；保存时保持 `********` 不变即表示沿用原值。

### 对话记忆
- 对话历史和长期记忆按会话隔离：QQ 私聊按“平台 + QQ 号”，群聊按“平台 + 群号 + QQ 号”，B 站弹幕按 UID，控制台聊天单独一份。
- 开启 `memory.enabled` 时，记忆保存在 `data/memory/sessions/` 下，每个会话一个文件。旧版本共用的 `data/memory/main.json` 不再读取。

### 功能
- ✅ 实时监控系统状态
- ✅ 配置管理
- ✅ 插件管理
- ✅ 知识库编辑
- ✅ 对话日志查看
- ✅ 直播控制
- ✅ 虚拟形象预览

### 特殊页面
- `/vrm-viewer` - VRM 3D模型预览
- `/tts` - TTS语音测试
- `/api/vmc/test` - VMC连接测试

## 🐛 故障排查

### 常见问题

1. **适配器无法连接**
   - 检查平台服务是否启动（NapCat、B站直播等）
   - 验证配置文件中的URL/端口
   - 查看日志中的错误信息

2. **AI无法回复**
   - 检查 LLM API Key 是否正确
   - 验证网络连接
   - 查看 bot.log 日志

3. **虚拟形象不工作**
   - 确认 Warudo/VSeeFace 已启动
   - 验证 VMC 端口配置
   - 检查模型文件路径

4. **插件加载失败**
   - 检查 Python 语法错误
   - 验证插件文件名（必须是 .py）
   - 查看控制台报错

## 🤝 贡献指南

1. **报告Bug**：提供详细复现步骤和日志
2. **功能建议**：说明使用场景和价值
3. **代码贡献**：
   - Fork 仓库
   - 创建特性分支
   - 提交 Pull Request

## 📄 许可证

MIT License

## 💡 下一步

- [ ] 阅读 `docs/FLOW_CHART.md` 了解完整流程
- [ ] 查看 `plugins/` 目录学习插件示例
- [ ] 修改 `config/agents.yaml` 自定义配置
- [ ] 尝试编写自己的插件

---

**提示**：首次启动时，框架会自动生成必要目录和配置文件。

