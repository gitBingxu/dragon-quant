@echo off
setlocal
set "CANONICAL=%~dp0..\dragon_quant\sim_trade\setup_jimeng_sidecar_windows.cmd"
if not exist "%CANONICAL%" (
  echo [ERROR] Missing canonical installer: "%CANONICAL%"
  exit /b 1
)
call "%CANONICAL%" %*
exit /b %ERRORLEVEL%
