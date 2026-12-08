@echo off
rem netwatch - Windows installer (BatchForge Coding Solutions)
rem Double-click to install or update netwatch on this PC. It asks for admin rights.
rem Uninstall: run   windows.bat -Uninstall
rem (Uses goto instead of if-blocks so folder names with parentheses, like "netwatch (1)", work.)

net session >nul 2>&1
if %errorlevel%==0 goto admin

echo Asking for administrator rights...
if "%~1"=="" goto elevate_plain
powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
goto elevate_done
:elevate_plain
powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
:elevate_done
if errorlevel 1 goto elevate_failed
exit /b

:elevate_failed
echo.
echo Could not get administrator rights.
echo Right-click windows.bat and choose "Run as administrator" instead.
pause
exit /b 1

:admin
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows.ps1" %*
echo.
echo (A copy of this output is saved in C:\ProgramData\netwatch\install.log)
pause
