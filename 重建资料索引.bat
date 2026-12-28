@echo off
set "PY=D:\Program Files\Python\Python311\python.exe"
if not exist "%PY%" set "PY=C:\Python311\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0tools\build_kb.py"
pause
