@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================
echo  板块量价雷达 V2 - 本地更新
echo ============================================

rem ---------- 1. 检查 Python ----------
set "PYBASE="
where python >nul 2>nul && set "PYBASE=python"
if not defined PYBASE (
    echo [错误] 没有找到 Python。
    echo        请安装 Python 3.11 或更高版本，并在安装时勾选 "Add Python to PATH"。
    echo        下载地址: https://www.python.org/downloads/
    pause
    exit /b 1
)
"%PYBASE%" -c "import sys; sys.exit(0 if sys.version_info >= (3,11,5) else 1)"
if errorlevel 1 (
    echo [错误] Python 版本过低。AKShare 1.20.74 需要 Python 3.11.5 或更高版本。
    "%PYBASE%" -c "import sys; print('当前版本:', sys.version.split()[0])"
    pause
    exit /b 1
)

rem ---------- 2. 隔离环境 ----------
if not exist ".venv\Scripts\python.exe" (
    echo [1/4] 首次运行，创建隔离环境 .venv ...
    "%PYBASE%" -m venv .venv
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败，请检查磁盘空间或权限。
        pause
        exit /b 1
    )
) else (
    echo [1/4] 已存在隔离环境 .venv
)
set "PY=.venv\Scripts\python.exe"

rem ---------- 3. 依赖 ----------
echo [2/4] 检查依赖（首次约 1-3 分钟）...
"%PY%" -m pip install --quiet --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络后重试。
    pause
    exit /b 1
)
"%PY%" -m pip check >nul 2>nul
if errorlevel 1 echo [提示] 依赖存在版本告警，已按 requirements.txt 固定版本继续。

rem ---------- 4. 抓取 ----------
echo [3/4] 抓取数据 ...
"%PY%" fetch.py
set "FETCH_RC=%errorlevel%"
if not "%FETCH_RC%"=="0" (
    echo [警告] 数据抓取不完整（退出码 %FETCH_RC%）。将使用本地已有缓存构建页面，并在页面上标注。
)

rem ---------- 5. 构建 ----------
echo [4/4] 生成页面 ...
"%PY%" build.py
if errorlevel 1 (
    echo [错误] 页面构建失败，index.html 未更新。请把上面的报错发出来。
    pause
    exit /b 1
)
if not exist "index.html" (
    echo [错误] 没有生成 index.html，构建未完成。
    pause
    exit /b 1
)

if not "%FETCH_RC%"=="0" (
    echo.
    echo 页面已生成，但本次数据不完整：请看页面顶部黄色提示和每行"数据日/状态"。
    start "" "index.html"
    pause
    exit /b 2
)

start "" "index.html"
echo.
echo 完成：数据已更新，页面已在浏览器打开。
pause
exit /b 0
