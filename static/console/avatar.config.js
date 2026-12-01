/*
 * MyBot 控制台 · 虚拟形象参数
 * ------------------------------------------------------------------
 * 这是唯一需要手动改的文件。模型文件到位后，通常只需要：
 *   1. 把模型文件夹放到 static/console/models/<模型名>/
 *   2. 把下面的 model.url 改成 .model3.json（Cubism 3/4/5）或 .model.json（Cubism 2）的路径
 *   3. 按实际效果微调 layout（缩放 / 位置）和 params（参数 ID）
 *
 * 也可以不改这里，直接在 config/agents.yaml 的 live2d 段里填：
 *   live2d: { enabled: true, model_path: static/console/models/xxx/, model_name: xxx, scale: 1.0, x_offset: 0, y_offset: 0 }
 * 控制台启动时会读取它并覆盖这里的 model.url / layout（agents.yaml 优先）。
 *
 * model.url 留空 = 显示占位槽（不加载任何模型、不请求任何模型文件）。
 */
window.MYBOT_AVATAR_CONFIG = {
  model: {
    // 例：'/static/console/models/my_model/my_model.model3.json'
    url: '',
    // 4 = Cubism 3/4/5 模型（.model3.json）；2 = Cubism 2 模型（.model.json）
    // 留 'auto' 时按文件后缀判断
    cubismVersion: 'auto',
  },

  // 运行库地址。默认走 CDN；内网/离线使用时把文件下载到 static/console/vendor/ 再改成本地路径。
  // 注意：Cubism Core 受 Live2D 许可约束，只能从官方下载，仓库里不附带。
  runtime: {
    pixi: 'https://cdn.jsdelivr.net/npm/pixi.js@6.5.10/dist/browser/pixi.min.js',
    cubismCore: 'https://cubism.live2d.com/sdk-web/cubismcore/live2dcubismcore.min.js',
    cubism2Core: 'https://cdn.jsdelivr.net/gh/dylanNew/live2d/webgl/Live2D/lib/live2d.min.js',
    display4: 'https://cdn.jsdelivr.net/npm/pixi-live2d-display@0.4.0/dist/cubism4.min.js',
    display2: 'https://cdn.jsdelivr.net/npm/pixi-live2d-display@0.4.0/dist/cubism2.min.js',
  },

  // 构图：以人物舞台区域为基准
  layout: {
    scale: 1.0,        // 在"自动适配高度"的基础上再乘的系数；>1 放大（贴得更近）
    fitHeight: 0.95,   // 自动适配：模型高度占舞台高度的比例；设为 0 关闭自动适配，直接用 scale
    anchorX: 0.5,      // 模型锚点（0~1），0.5 = 水平居中
    anchorY: 0.5,
    offsetX: 0,        // 像素偏移（正数向右）
    offsetY: 0,        // 像素偏移（正数向下）。半身近景常用正值把头部往下拉
    workScale: 0.85,   // 工作模式下模型缩到小监视窗里时额外的缩放
  },

  // 参数 ID。官方标准模型（Cubism 4）一般不用改；Cubism 2 模型或自定义命名的模型要对照模型的 cdi3.json / 编辑器改。
  params: {
    angleX: 'ParamAngleX', angleY: 'ParamAngleY', angleZ: 'ParamAngleZ',
    bodyAngleX: 'ParamBodyAngleX', bodyAngleY: 'ParamBodyAngleY',
    eyeBallX: 'ParamEyeBallX', eyeBallY: 'ParamEyeBallY',
    eyeLOpen: 'ParamEyeLOpen', eyeROpen: 'ParamEyeROpen',
    mouthOpen: 'ParamMouthOpenY', mouthForm: 'ParamMouthForm',
    breath: 'ParamBreath',
    cheek: 'ParamCheek',
  },
  // Cubism 2 模型常用的旧命名，cubismVersion 为 2 时自动替换上面的同名项
  params2: {
    angleX: 'PARAM_ANGLE_X', angleY: 'PARAM_ANGLE_Y', angleZ: 'PARAM_ANGLE_Z',
    bodyAngleX: 'PARAM_BODY_ANGLE_X', bodyAngleY: 'PARAM_BODY_ANGLE_Y',
    eyeBallX: 'PARAM_EYE_BALL_X', eyeBallY: 'PARAM_EYE_BALL_Y',
    eyeLOpen: 'PARAM_EYE_L_OPEN', eyeROpen: 'PARAM_EYE_R_OPEN',
    mouthOpen: 'PARAM_MOUTH_OPEN_Y', mouthForm: 'PARAM_MOUTH_FORM',
    breath: 'PARAM_BREATH',
    cheek: 'PARAM_CHEEK',
  },

  // 呼吸：周期（秒）与幅度
  breath: {
    enabled: true,
    period: 3.6,         // 一次呼吸的秒数，越大越慢越"静"
    amount: 1.0,         // ParamBreath 振幅（0~1）
    bodySway: 1.2,       // 身体随呼吸的轻微晃动角度（度）
    headSway: 0.8,       // 头部随呼吸的轻微起伏（度）
  },

  // 眨眼：custom=true 时由控制台接管（会关闭模型自带的眨眼，避免两套叠加）
  blink: {
    custom: true,
    intervalMin: 2.2,    // 两次眨眼的最短间隔（秒）
    intervalMax: 6.0,
    closeTime: 0.07,     // 闭眼用时
    holdTime: 0.04,      // 闭合停留
    openTime: 0.13,      // 睁眼用时
    doubleBlinkChance: 0.18, // 连眨两次的概率
  },

  // 视线 / 头部跟随鼠标
  gaze: {
    enabled: true,
    headRange: 18,       // 头部转动最大角度（度）
    bodyRange: 6,
    eyeRange: 1.0,       // 眼球最大偏移（参数值）
    smoothing: 0.12,     // 跟随平滑系数（0~1，越小越"柔"、越慢）
    idleReturn: 2.5,     // 鼠标离开舞台多少秒后回正
  },

  // 说话口型：没有 TTS 音频时，按回复文字长度模拟开合
  lipSync: {
    charsPerSecond: 7,   // 模拟语速
    minDuration: 1.2,
    maxDuration: 14,
    gain: 0.9,           // 开口幅度
  },

  // 对话状态 → 动作组 / 表情（名称要和模型里的 motion group / expression 名称一致；不存在的会被忽略）
  states: {
    idle:      { motion: 'Idle' },
    listening: { expression: null },   // 用户正在输入
    thinking:  { expression: null },   // 等待 AI 回复
    speaking:  { expression: null },
  },

  // 回复文本里出现关键词时切换的表情（expression 名称按模型实际填写）
  emotions: [
    { keywords: ['哈哈', '开心', '太好了', '嘿嘿', '~♪'], expression: null, motion: null },
    { keywords: ['抱歉', '难过', '对不起', '可惜'],      expression: null, motion: null },
    { keywords: ['哼', '生气', '不许'],                  expression: null, motion: null },
    { keywords: ['诶', '欸', '真的吗', '？！'],           expression: null, motion: null },
  ],
  emotionHoldSeconds: 6,

  // 点击模型的命中区域 → 动作 / 表情（HitArea 名称见模型的 model3.json → HitAreas）
  hitAreas: {
    Head: { motion: null, expression: null },
    Body: { motion: 'TapBody', expression: null },
  },
};
