@echo off
title Minecraft Bridge for MyBot
echo ========================================
echo   🧩 Minecraft 桥接器一键启动
echo ========================================
echo.

:: 切换到脚本所在目录
cd /d "%~dp0"

:: 检查 Node.js 是否安装
where node >nul 2>nul
if %errorlevel% neq 0 (
    echo [错误] 未找到 Node.js，请先安装 Node.js
    pause
    exit /b 1
)

:: 检查 index.js 是否存在
if not exist "index.js" (
    echo [错误] 未找到 index.js 文件，请确保该文件存在
    pause
    exit /b 1
)

:: 检查依赖是否安装（node_modules 是否存在）
if not exist "node_modules" (
    echo [提示] 未检测到 node_modules，正在安装依赖（可能需要几分钟）...
    echo 使用国内镜像加速...
    call npm install --registry=https://registry.npmmirror.com mineflayer mineflayer-pathfinder vec3 ws
    if %errorlevel% neq 0 (
        echo [错误] 依赖安装失败，请检查网络或手动运行 npm install
        pause
        exit /b 1
    )
    echo [提示] 依赖安装完成！
)

:: ===== 连接地址（按需取消注释修改）=====
:: MyBot 中转地址：桥接器和 MyBot 不在同一台电脑时改成 MyBot 电脑的 IP，并填写令牌
:: set MYBOT_WS_URL=ws://127.0.0.1:8000/ws/minecraft
:: set MYBOT_TOKEN=这里填 config/.env 里的 MYBOT_ADMIN_TOKEN
:: Minecraft 服务器地址默认用控制台「Minecraft」页的配置；要强制覆盖时再设置：
:: set MC_HOST=127.0.0.1
:: set MC_PORT=25565
:: set MC_USER=MyBot_AI
:: set MC_AUTH=offline

:: 启动桥接器
echo.
echo [信息] 正在启动 Minecraft 桥接器...
echo ⚠️  请确保 MyBot（Python）已经运行，并且 WebSocket 服务已开启（端口 8000）。
echo ========================================
echo.

node index.js

:: 如果程序意外退出，暂停以显示错误
echo.
echo [信息] 桥接器已退出，按任意键关闭窗口...
pause