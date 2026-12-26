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
    echo The service manager may have stopped only its own child process after a startup timeout.
    echo Do not uninstall or delete the backup. Review the installer output and backend-service.log.
    pause
    exit /b 3
)

if not "%RESULT%"=="0" (
    echo.
    echo DGM-MAT update did not complete. A graceful shutdown may already have been requested.
    echo Review the message above and verify the runtime and backup before retrying.
    pause
    exit /b %RESULT%
)

echo.
echo DGM-MAT update completed. Full runtime and queue-worker readiness passed.
echo Open DGM-MAT Chat from the desktop shortcut when available.
echo If the shortcut is missing, run: "C:\ProgramasGodMode\DGM-MAT\installed\DGM-MAT.exe" --cockpit-only
pause
exit /b 0
