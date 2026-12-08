@echo off
chcp 65001 >nul
setlocal
rem 로그온 작업 제거 (자동 실행 해제). 작업이 띄운 호스트만 끔. 이후 수동 실행: start.bat --foreground
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0service\service.ps1" uninstall
set "RC=%ERRORLEVEL%"
if not "%YTKO_NOPAUSE%"=="1" pause
exit /b %RC%
