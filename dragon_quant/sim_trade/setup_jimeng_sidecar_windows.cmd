@echo off
setlocal
set "SCRIPT=%~dp0setup_jimeng_sidecar_windows.ps1"
if not exist "%SCRIPT%" (
  echo [ERROR] Missing PowerShell installer next to this .cmd: "%SCRIPT%"
  set "RC=1"
  goto :done
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT%" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo [ERROR] Windows gm sidecar installation failed, exit code %RC%.
) else (
  echo.
  echo [OK] Windows gm sidecar installed and offline import/hello verification passed.
)
:done
if /i not "%DQ_WINDOWS_SIDECAR_NO_PAUSE%"=="1" if "%~1"=="" (
  echo "%CMDCMDLINE%" | findstr /i /c:" /c " >nul && pause
)
exit /b %RC%
