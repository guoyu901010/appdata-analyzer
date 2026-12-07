@echo off
rem Build a single-file exe. Requires PyInstaller (pip install pyinstaller).
setlocal
cd /d "%~dp0"
python -m PyInstaller --noconfirm --clean --windowed --onefile --name AppDataAnalyzer ^
    --icon "%~dp0icon.ico" --version-file "%~dp0version_info.txt" ^
    --distpath "%~dp0dist" --workpath "%~dp0build" --specpath "%~dp0build" "%~dp0main.py"
if errorlevel 1 (
    echo.
    echo Packaging failed.
    exit /b 1
)
echo.
echo Done: %~dp0dist\AppDataAnalyzer.exe
endlocal
