@echo off
call venv\Scripts\activate.bat
FOR /F "tokens=1,2 delims==" %%A IN (.env) DO SET %%A=%%B
echo Starting server at http://localhost:5000
echo Open your browser and go to: http://localhost:5000
python app.py
