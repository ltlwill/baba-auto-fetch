@echo off
chcp 65001 >nul
REM 启动专用 Chrome（带 CDP 调试端口），用于首次手动登录阿里国际站
REM 登录一次后登录态会永久保存在 .chrome-profile 目录

set CHROME="C:\Program Files\Google\Chrome\Application\chrome.exe"
set PROFILE="%~dp0.chrome-profile"
set PORT=9222

echo 正在启动专用 Chrome（端口 %PORT%）...
echo.
echo 首次使用请在打开的窗口里手动登录阿里国际站，登录后关闭窗口即可。
echo 之后运行 python main.py 会自动复用这个登录态。
echo.

start "" %CHROME% --remote-debugging-port=%PORT% --user-data-dir=%PROFILE% --no-first-run --no-default-browser-check --disable-blink-features=AutomationControlled --disable-features=Translate,MediaRouter,OptimizationHints --disable-background-timer-throttling --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --disable-infobars --window-size=1920,1080 --start-maximized https://www.alibaba.com/

timeout /t 5 /nobreak >nul
echo.
echo Chrome 已启动。请完成登录后关闭本窗口。
pause
