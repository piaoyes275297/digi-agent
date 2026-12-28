@echo off
setlocal
set "PY=D:\Program Files\Python\Python311\python.exe"
if not exist "%PY%" set "PY=C:\Python311\python.exe"
if not exist "%PY%" set "PY=python"
echo [数字员工] 使用解释器: %PY%
"%PY%" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 goto fail
echo [数字员工] 建立资料索引（首次约 1-2 分钟）...
"%PY%" "%~dp0tools\build_kb.py"
echo.
echo [数字员工] 安装完成，双击「启动数字员工.vbs」即可。
pause
exit /b 0
:fail
echo 安装失败，请检查网络或 Python 环境。
pause
exit /b 1
