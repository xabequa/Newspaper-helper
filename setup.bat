@echo off
echo === Indian Express AI Summarizer Setup ===
echo.

REM Check Python
python --version >nul 2>&1
IF %ERRORLEVEL% NEQ 0 (
    echo ERROR: Python not found. Please install Python 3.9+ from python.org
    pause
    exit /b 1
)

echo [1/3] Creating virtual environment...
python -m venv venv

echo [2/3] Installing dependencies...
call venv\Scripts\activate.bat
pip install -r requirements.txt

echo [3/3] Setup complete!
echo.
echo Next steps:
echo   1. Open .env file and add your Gemini API key
echo   2. Run: start.bat
echo.
pause
