# 本地浏览器依赖

为保证 VRM 展示不依赖外部 CDN，保留以下固定版本的浏览器模块：

- Three.js 0.160.0，来自 npm `three` 官方发布包，许可证见 `three/LICENSE`。
- @pixiv/three-vrm 2.1.0，来自 npm 同名官方发布包，与 Three.js 0.160.0 匹配，许可证见 `three-vrm/LICENSE`。

文件保持官方发布内容；模块由页面 import map 解析。更新时同时检查 GLTFLoader、OrbitControls、BufferGeometryUtils 与 VRM 的兼容性。
