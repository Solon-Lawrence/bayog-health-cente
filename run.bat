@echo off
setlocal
cd /d "%~dp0"

set "PY="
if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
) else if exist "venv\Scripts\python.exe" (
    set "PY=venv\Scripts\python.exe"
) else (
    where py >nul 2>nul && (
        set "PY=py"
    ) || (
        where python >nul 2>nul && set "PY=python"
    )
)

if "%PY%"=="" (
    echo [ERROR] Python was not found in PATH.
    echo Please install Python 3.10+ from https://www.python.org/downloads/
    echo and check "Add Python to PATH" during installation.
    pause
    exit /b 1
)

echo Using Python: %PY%
"%PY%" --version

"%PY%" -c "import fastapi, uvicorn, jinja2, bcrypt, openpyxl, dotenv, itsdangerous" >nul 2>nul
if errorlevel 1 (
    echo Installing missing dependencies from requirements.txt...
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies. Check your internet connection or Python setup.
        pause
        exit /b 1
    )
)

if "%BAYOG_HOST%"=="" set "BAYOG_HOST=127.0.0.1"

echo.
echo Starting Barangay Bayog Health Center (FastAPI)...
echo Web App: http://%BAYOG_HOST%:8000
echo Press Ctrl+C to stop the server.
echo.

REM Open the browser automatically after 2 seconds so double-clicking run.bat launches the app
start "" /b cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:8000"

"%PY%" -m uvicorn main:app --host %BAYOG_HOST% --port 8000
echo.
echo Server stopped.
pause
