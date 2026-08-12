@echo off
chcp 65001 >nul
echo ========================================
echo  T9110 ScanPorts - Build EXE
echo ========================================
echo.

echo [1/2] Installing dependencies...
pip install pymodbus pyserial pyinstaller
echo.

echo [2/2] Building EXE...
pyinstaller --onefile --console --name T9110_ScanPorts ^
    --hidden-import=pymodbus.client ^
    --hidden-import=pymodbus.framer ^
    --hidden-import=serial.tools.list_ports ^
    scan_ports.py
echo.

echo ========================================
if exist dist\T9110_ScanPorts.exe (
    echo  Build successful!
    echo  EXE: dist\T9110_ScanPorts.exe
) else (
    echo  Build failed. Check errors above.
)
echo ========================================
pause
