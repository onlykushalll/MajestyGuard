@echo off
REM run_ui.bat — Launch MajestyGuard Dynamic Island UI
REM Start AFTER the daemon is running.
REM Python: MG_PYTHON override, else the repo's own .venv, else the known local venvs.
IF NOT "%MG_PYTHON%"=="" (
    SET "VENV=%MG_PYTHON%"
) ELSE IF EXIST "%~dp0..\.venv\Scripts\python.exe" (
    SET "VENV=%~dp0..\.venv\Scripts\python.exe"
) ELSE (
    echo No Python environment found. Create .venv in the repository or set MG_PYTHON.
    exit /b 1
)
SET "UI=%~dp0..\ui\main.py"

echo Starting MajestyGuard Dynamic Island and soft-lock shield...
"%VENV%" "%UI%"
