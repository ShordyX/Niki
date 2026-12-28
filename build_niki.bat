@echo off
setlocal
cd /d "%~dp0"

echo [Niki] Checking Python...
python --version
if errorlevel 1 (
    echo [ERROR] Could not launch python. Check permissions / RUNASADMIN compatibility flag.
    pause
    exit /b 1
)

echo [Niki] Checking dependencies, generating icon, and building dist\Niki.exe...
python build_niki.py
if errorlevel 1 exit /b 1

echo [Niki] Running verification checks (syntax, AppData, responsive UI)...
python verify_niki.py
if errorlevel 1 exit /b 1

echo.
echo [DONE] Build complete: %~dp0dist\Niki.exe
pause
