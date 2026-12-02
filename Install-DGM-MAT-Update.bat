@echo off
setlocal
for %%I in ("%~dp0.") do set "PACKAGE_ROOT=%%~fI"
set "UPDATER=%PACKAGE_ROOT%\scripts\install_dgm_mat_update.ps1"

if not exist "%UPDATER%" (
    echo DGM-MAT update package is incomplete.
    echo Missing: "%UPDATER%"
    pause
    exit /b 2
)

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%UPDATER%" -PackageRoot "%PACKAGE_ROOT%"
set "RESULT=%ERRORLEVEL%"

if "%RESULT%"=="3" (
    echo.
    echo The new DGM-MAT version was installed and backed up, but runtime startup/readiness failed.
    echo Do not uninstall or delete the backup. Review the installer output and backend-service.log.
    pause
    exit /b 3
)

if not "%RESULT%"=="0" (
    echo.
    echo DGM-MAT update did not complete. No automatic process termination was attempted.
    echo Review the message above and keep the existing installation.
    pause
    exit /b %RESULT%
)

echo.
echo DGM-MAT update completed. Full runtime and queue-worker readiness passed.
echo Open DGM-MAT Chat from the desktop shortcut when needed.
pause
exit /b 0
