@echo off
REM =====================================================================
REM  MyAgent 一键启动脚本（Windows）
REM  作用：在后台同时拉起
REM    1) uvicorn 智能体服务（监听本地 127.0.0.1:8000）
REM    2) cloudflared 内网穿透隧道（把公网域名映射到本地 8000）
REM  双击本文件即可启动；停止时按 Ctrl+C 或直接关闭弹出的窗口。
REM =====================================================================

setlocal

REM --- 基本配置（按需修改）---
set "PORT=8000"
set "CLOUDFLARED=C:\Program Files (x86)\cloudflared\cloudflared.exe"

REM --- 上游 LLM 配置 ---
REM     paratera 平台，模型 GLM-5.2，OpenAI 兼容接口
REM     key / base_url / model 从用户环境变量读取（用 [Environment]::SetEnvironmentVariable 设定，不在脚本里留明文）。
REM     若环境变量没设，回退到下面的默认值（key 需自行设置）。
if not defined PRL_BASE_URL set "PRL_BASE_URL=https://llmapi.paratera.com/v1"
if not defined PRL_MODEL    set "PRL_MODEL=GLM-5.2"
if not defined PRL_API_KEY  set "PRL_API_KEY="
echo [LLM] base_url=%PRL_BASE_URL%  model=%PRL_MODEL%  key_set=%PRL_API_KEY:~0,3%***

REM --- skill 来源（外部共享 skill 库；不设则只用 MyAgent 自带 skills/）---
if defined SKILLSHUB_DIR echo [skills] hub=%SKILLSHUB_DIR%

REM --- 切到脚本所在目录（保证 app.py 能被找到）---
cd /d "%~dp0"

echo [1/3] 检查 Python ...
python --version >nul 2>&1
if errorlevel 1 (
    echo [错误] 未找到 Python，请先安装 Python 3 并加入 PATH。
    pause
    exit /b 1
)

echo [2/3] 检查依赖 fastapi / uvicorn ...
python -c "import fastapi, uvicorn" 2>nul
if errorlevel 1 (
    echo       缺少依赖，正在安装：pip install -r requirements.txt
    pip install -r requirements.txt
)

echo [3/3] 检查 cloudflared ...
if not exist "%CLOUDFLARED%" (
    echo [错误] 未找到 cloudflared：%CLOUDFLARED%
    echo        请先安装：winget install --id Cloudflare.cloudflared
    pause
    exit /b 1
)

echo.
echo ============================================================
echo  正在启动本地智能体服务（端口 %PORT%）...
echo  正在建立 cloudflared 公网隧道...
echo  隧道窗口里会打印一行 https://xxxx.trycloudflare.com
echo  那就是你的公网地址，复制到广场向导即可。
echo  停止：关闭本窗口和弹出的隧道窗口，或按 Ctrl+C。
echo ============================================================
echo.

REM --- 后台启动 uvicorn（新窗口）---
start "MyAgent - uvicorn" cmd /k python -m uvicorn src.app:app --host 127.0.0.1 --port %PORT%

REM --- 稍等本地服务起来再建隧道，避免 cloudflared 连空端口 ---
timeout /t 2 /nobreak >nul

REM --- 在新窗口启动 cloudflared，输出重定向到日志文件（便于抓公网地址）---
set "LOG=%~dp0.cloudflared.log"
if exist "%LOG%" del "%LOG%"
start "MyAgent - tunnel" cmd /c ""%CLOUDFLARED%" tunnel --url http://127.0.0.1:%PORT% > "%LOG%" 2>&1"

REM --- 轮询日志，最多等 30 秒，抓出 trycloudflare 公网地址 ---
set "URL="
for /L %%i in (1,1,30) do (
    if not defined URL (
        timeout /t 1 /nobreak >nul
        for /f "delims=" %%u in ('findstr /R /C:"https://[a-z0-9-]*\.trycloudflare\.com" "%LOG%" 2^>nul') do (
            set "URL=%%u"
        )
    )
)

REM --- 从匹配行里截取纯 https://xxx.trycloudflare.com ---
if defined URL (
    for /f "delims=" %%u in ('powershell -NoProfile -Command "([regex]::Match('%URL%','https://[a-z0-9-]+\.trycloudflare\.com')).Value"') do set "URL=%%u"
)

if defined URL (
    >  public_url.txt echo # MyAgent 公网地址（每次启动脚本会刷新，以本文件最新内容为准）
    >> public_url.txt echo # 生成时间: %DATE% %TIME%
    >> public_url.txt echo public_url=%URL%
    >> public_url.txt echo base_url=%URL%/v1
    echo ------------------------------------------------------------
    echo  公网地址已写入 public_url.txt
    echo    baseUrl    = %URL%/v1
    echo    credential = 你在 .env 中配置的 AGENT_API_KEY
    echo ------------------------------------------------------------
) else (
    echo [警告] 30 秒内未抓到公网地址，请查看 .cloudflared.log。
)

echo.
echo 隧道运行中（在"MyAgent - tunnel"窗口）。停止请关闭本窗口和隧道窗口。
echo.
pause

REM --- 顺手收尾本地服务与隧道 ---
taskkill /FI "WINDOWTITLE eq MyAgent - uvicorn*" /F >nul 2>&1
taskkill /FI "WINDOWTITLE eq MyAgent - tunnel*" /F >nul 2>&1
endlocal
