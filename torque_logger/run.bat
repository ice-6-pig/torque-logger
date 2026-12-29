@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul && set "PY=py" || set "PY=python"
%PY% -c "import serial, openpyxl, pymodbus, matplotlib" 2>nul
if errorlevel 1 (
  echo 首次运行, 正在安装依赖 (pyserial / openpyxl / pymodbus / matplotlib) ...
  %PY% -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
)
%PY% torque_logger.py
if errorlevel 1 pause
