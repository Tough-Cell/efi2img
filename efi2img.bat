@echo off
rem efi2img launcher for Windows. Put this folder in PATH to use "efi2img xxx.efi".
setlocal
set "PYEXE="
where python >nul 2>nul && set "PYEXE=python"
if not defined PYEXE (where py >nul 2>nul && set "PYEXE=py")
if not defined PYEXE (
    echo efi2img: Python 3 was not found. Install it from https://www.python.org/
    exit /b 1
)
"%PYEXE%" "%~dp0efi2img.py" %*
endlocal
