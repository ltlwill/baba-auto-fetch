@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo 用法:
echo   run.bat                      使用 config.yaml 里的默认关键词
echo   run.bat "关键词"              指定关键词
echo   run.bat "关键词" 20           联系方式只采 20 个商家（先小量试跑）
echo   run.bat "关键词" 20 100       再加: 列表最多采 100 条
echo.
echo 已固定带 --unattended（全程不等待键盘输入，人可以离开并锁屏）:
echo   遇验证码自动等待 60-120 秒复查，最多 3 轮；仍不通过就跳过当前条目
echo   需要「有人值守」时直接用: python main.py -k "关键词" --attended
echo.

if "%~1"=="" (
    python main.py --unattended
) else if "%~2"=="" (
    python main.py -k "%~1" --unattended
) else if "%~3"=="" (
    python main.py -k "%~1" --contact-limit %2 --unattended
) else (
    python main.py -k "%~1" --contact-limit %2 --max-items %3 --unattended
)
pause
