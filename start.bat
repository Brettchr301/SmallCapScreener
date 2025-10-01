@echo off
title McKinsey Small Cap Screener

echo Starting McKinsey Small Cap Screener...
echo.

:: Start backend
start "Screener Backend" cmd /k "cd /d C:\Users\BrettC\Documents\SmallCapScreener\backend && python -m uvicorn main:app --host 0.0.0.0 --port 8888 --reload"

:: Start frontend
start "Screener Frontend" cmd /k "cd /d C:\Users\BrettC\Documents\SmallCapScreener\frontend && npx vite --port 3000"

:: Wait for servers to start then open browser
timeout /t 5 /nobreak >nul
start http://localhost:3000

echo Screener is running!
echo   Backend:  http://localhost:8888
echo   Frontend: http://localhost:3000
echo.
echo Close this window - servers will keep running in their own windows.
timeout /t 3 /nobreak >nul
