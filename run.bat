@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    set PY=.venv\Scripts\python.exe
) else (
    where py >nul 2>nul && (set PY=py) || (set PY=python)
)
echo Starting Barangay Bayog Health Center (FastAPI)...
echo Web App:    http://localhost:8000
echo Swagger UI: http://localhost:8000/docs
%PY% -m uvicorn main:app --host 0.0.0.0 --port 8000
pause
