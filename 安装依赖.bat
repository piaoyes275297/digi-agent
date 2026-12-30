@echo off
setlocal
set "PY=D:\Program Files\Python\Python311\python.exe"
if not exist "%PY%" set "PY=C:\Python311\python.exe"
if not exist "%PY%" set "PY=python"
echo [数字员工] 使用解释器: %PY%
"%PY%" -c "import sys" >nul 2>nul
if errorlevel 1 goto nopy
echo [数字员工] 正在安装运行依赖，会自动尝试国内镜像...
"%PY%" -m pip install --prefer-binary --timeout 20 --retries 1 --trusted-host pypi.tuna.tsinghua.edu.cn -i https://pypi.tuna.tsinghua.edu.cn/simple -r "%~dp0requirements.txt"
if not errorlevel 1 goto installed
echo [数字员工] 清华源没连上，换阿里云镜像再试...
"%PY%" -m pip install --prefer-binary --timeout 20 --retries 1 --trusted-host mirrors.aliyun.com -i https://mirrors.aliyun.com/pypi/simple/ -r "%~dp0requirements.txt"
if not errorlevel 1 goto installed
echo [数字员工] 阿里云镜像没连上，换腾讯云镜像再试...
"%PY%" -m pip install --prefer-binary --timeout 20 --retries 1 --trusted-host mirrors.cloud.tencent.com -i https://mirrors.cloud.tencent.com/pypi/simple -r "%~dp0requirements.txt"
if not errorlevel 1 goto installed
echo [数字员工] 国内镜像都没连上，最后试一次官方源...
"%PY%" -m pip install --prefer-binary --timeout 20 --retries 1 -r "%~dp0requirements.txt"
if not errorlevel 1 goto installed
goto fail

:installed
echo [数字员工] 建立资料索引（首次约 1-2 分钟）...
"%PY%" "%~dp0tools\build_kb.py"
echo.
echo [数字员工] 安装完成，双击「启动数字员工.vbs」即可。
pause
exit /b 0

:nopy
echo.
echo [数字员工] 没找到 Python。请先安装 Python 3.11，安装时勾选 "tcl/tk and IDLE"，装好后再运行本脚本。
pause
exit /b 1

:fail
echo.
echo [数字员工] 依赖安装失败：多半是这台电脑网络不通，或上面几个镜像源都连不上。
echo            请检查网络后重新运行本脚本；还不行就把前面的报错截图发给信息部。
pause
exit /b 1
