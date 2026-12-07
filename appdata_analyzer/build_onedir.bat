@echo off
rem Build a folder-based ("onedir") distribution: faster startup than --onefile,
rem because nothing is unpacked to %TEMP% on every launch. Requires PyInstaller.
rem Output: dist_onedir\AppDataAnalyzer\AppDataAnalyzer.exe (launch that one).
setlocal
cd /d "%~dp0"
python -m PyInstaller --noconfirm --clean --windowed --onedir --name AppDataAnalyzer ^
    --icon "%~dp0icon.ico" --version-file "%~dp0version_info.txt" ^
    --distpath "%~dp0dist_onedir" --workpath "%~dp0build_onedir" --specpath "%~dp0build_onedir" "%~dp0main.py"
if errorlevel 1 (
    echo.
    echo Packaging failed.
    exit /b 1
)
echo.
echo Done: %~dp0dist_onedir\AppDataAnalyzer\AppDataAnalyzer.exe
endlocal
