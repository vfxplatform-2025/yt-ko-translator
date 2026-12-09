@echo off
chcp 65001 >nul
setlocal
rem 로그온 작업이 띄운 번역 호스트만 다시 시작 (git pull 후). 수동으로 띄운 호스트는 건드리지 않음
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0service\service.ps1" restart
set "RC=%ERRORLEVEL%"
if not "%YTKO_NOPAUSE%"=="1" pause
exit /b %RC%
