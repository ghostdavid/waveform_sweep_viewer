@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist .venv\Scripts\python.exe (
    py -3.14 -m venv .venv
    if errorlevel 1 exit /b 1
)
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 exit /b 1
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean SweepWaveViewer.spec
if errorlevel 1 exit /b 1
.venv\Scripts\python.exe -B -c "import sys; from pathlib import Path; from app_info import PACKAGE_NAME; d = Path('dist') / PACKAGE_NAME; exe = d / (PACKAGE_NAME + '.exe'); exe.is_file() and (d / '_internal' / 'assets' / 'systemsi-sweep.ico').is_file() or sys.exit(f'Incomplete build output: {d}'); print(f'Output directory: {d}'); print(f'Executable: {exe}')"
if errorlevel 1 exit /b 1
exit /b 0
