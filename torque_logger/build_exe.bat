@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul && set "PY=py" || set "PY=python"
echo 安装/更新打包依赖...
%PY% -m pip install --upgrade pyinstaller pyserial openpyxl pymodbus matplotlib
echo.
echo 开始打包 (单文件, 无控制台窗口)...
%PY% -m PyInstaller --noconsole --onefile --clean --name "TorqueLogger" --collect-all openpyxl --collect-all matplotlib --collect-all pymodbus --hidden-import serial.tools.list_ports --hidden-import matplotlib.backends.backend_tkagg --add-data "cmk_template.xlsx;." torque_logger.py
echo.
if exist "dist\TorqueLogger.exe" (
  echo 打包成功! 产物: dist\TorqueLogger.exe
) else (
  echo 打包失败, 请查看上方错误信息
)
pause
