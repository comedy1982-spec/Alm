@echo off
setlocal EnableExtensions
chcp 65001 >nul
title ECU-ALM
cd /d "%~dp0"

echo.
echo  ========================================
echo   ECU-ALM  ASPICE PAM 4.0
echo  ========================================
echo.

set "VENV=%~dp0.venv"
set "PY=%VENV%\Scripts\python.exe"
set "BASE="
set "OLDVER="
set "VERFILE=%TEMP%\ecualm_pyver_%RANDOM%.txt"

rem ---- 1. an existing virtual environment is used as it is ----
if not exist "%PY%" goto :findpython
"%PY%" -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 3)" >nul 2>&1
if not errorlevel 1 goto :venvok
echo  The .venv folder no longer works - Python was moved, updated or removed.
echo  Recreating it...
rmdir /s /q "%VENV%"

:findpython
echo  Looking for Python 3.9 or newer...

rem ---- 2. a Python chosen by the user:  setx ECUALM_PYTHON "C:\...\python.exe" ----
if not defined ECUALM_PYTHON goto :try_path
set "EP=%ECUALM_PYTHON:"=%"
set CAND="%EP%"
call :check
if defined BASE goto :found
echo  ECUALM_PYTHON does not point to Python 3.9 or newer: %EP%

:try_path
rem ---- 3. the py launcher, then python / python3 on PATH ----
set CAND=py -3
call :check
if defined BASE goto :found
set CAND=python
call :check
if defined BASE goto :found
set CAND=python3
call :check
if defined BASE goto :found

rem ---- 4. the usual install folders, for a Python that is not on PATH ----
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*" "%ProgramFiles(x86)%\Python3*" "%SystemDrive%\Python3*" "%USERPROFILE%\anaconda3" "%USERPROFILE%\miniconda3" "%LOCALAPPDATA%\anaconda3" "%LOCALAPPDATA%\miniconda3" "%ProgramData%\anaconda3" "%ProgramData%\miniconda3") do (
  if not defined BASE if exist "%%~D\python.exe" (
    set CAND="%%~D\python.exe"
    call :check
  )
)
if defined BASE goto :found
for %%F in ("%LOCALAPPDATA%\Microsoft\WindowsApps\python3.*.exe") do (
  if not defined BASE (
    set CAND="%%~F"
    call :check
  )
)
if defined BASE goto :found
goto :nopython

:found
%BASE% -c "import sys; print(sys.version.split()[0])" > "%VERFILE%" 2>nul
set /p FOUNDVER=<"%VERFILE%"
del "%VERFILE%" >nul 2>&1
echo  Python %FOUNDVER% found: %BASE%
if exist "%VENV%" rmdir /s /q "%VENV%"
echo  Creating virtual environment...
%BASE% -m venv "%VENV%"
if errorlevel 1 goto :venvfail
if not exist "%PY%" goto :venvfail

:venvok
rem ---- libraries: installed on first run, and again whenever requirements.txt changed (after git pull) ----
rem The program itself runs from this folder, so it is not installed as a package -
rem that keeps old pip versions working (pip before 21.3 cannot do "pip install -e" without setup.py).
"%PY%" -c "import docx, pdfplumber, pymupdf, openpyxl, PIL" >nul 2>&1
if errorlevel 1 goto :install
fc /b "%~dp0requirements.txt" "%VENV%\requirements.installed" >nul 2>&1
if errorlevel 1 goto :install
goto :installed
:install
set "PIPLOG=%VENV%\pip-install.log"
echo  Installing libraries - first run or after an update, takes a few minutes...
"%PY%" -m pip install --disable-pip-version-check --no-input -q --retries 0 --timeout 10 --upgrade pip >nul 2>&1
"%PY%" -m pip install --disable-pip-version-check --no-input --retries 2 --timeout 30 -r "%~dp0requirements.txt" > "%PIPLOG%" 2>&1
if errorlevel 1 goto :pipfail
echo.
echo  [ERROR] Installing the libraries failed. Last lines from pip:
echo  ----------------------------------------------------------------
powershell -NoProfile -Command "Get-Content -LiteralPath $env:PIPLOG -Tail 15" 2>nul || type "%PIPLOG%"
echo  ----------------------------------------------------------------
findstr /i /c:"CERTIFICATE_VERIFY_FAILED" /c:"SSLError" /c:"SSL:" "%PIPLOG%" >nul 2>&1
if not errorlevel 1 goto :pipssl
findstr /i /c:"ProxyError" /c:"Max retries" /c:"Could not fetch" /c:"ConnectTimeout" /c:"NewConnectionError" /c:"getaddrinfo" /c:"Temporary failure" /c:"No matching distribution" /c:"Network is unreachable" "%PIPLOG%" >nul 2>&1
if not errorlevel 1 goto :pipnet
echo  Full log: %PIPLOG%
echo  Please send the lines above to whoever maintains ECU-ALM.
goto :end
:pipnet
echo  pip could not reach the package server pypi.org.
echo  On a company network a proxy is usually needed. Set it in this window, then run again:
echo      set HTTPS_PROXY=http://proxy-address:port
echo      run_windows.bat
echo  Ask IT for the proxy address if you do not know it.
goto :end
:pipssl
echo  The company network replaces the HTTPS certificate of pypi.org, so pip does not trust it.
echo  Tell pip to trust the package servers, then run again:
echo      "%PY%" -m pip config set global.trusted-host "pypi.org files.pythonhosted.org"
echo      run_windows.bat
goto :end

:end

rem ---- CAND holds a command; sets BASE when it runs Python 3.9+, OLDVER when it runs an older Python ----
:check
%CAND% -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 3)" >nul 2>&1
set "RC=%errorlevel%"
if "%RC%"=="0" set "BASE=%CAND%"
if not "%RC%"=="3" exit /b 0
%CAND% -c "import sys; print(sys.version.split()[0])" > "%VERFILE%" 2>nul
set /p OLDVER=<"%VERFILE%"
del "%VERFILE%" >nul 2>&1
exit /b 0

:nopython
echo.
if defined OLDVER echo  [ERROR] Found Python %OLDVER%, but ECU-ALM needs Python 3.9 or newer.
if not defined OLDVER echo  [ERROR] Python 3.9 or newer was not found on this PC.
echo.
echo  Searched: py launcher, python, python3, ECUALM_PYTHON,
echo            %%LOCALAPPDATA%%\Programs\Python, Program Files, C:\Python3x, Anaconda/Miniconda.
echo  Note: a "python" command that only opens the Microsoft Store is a shortcut, not Python.
echo.
echo  Fix - pick one:
echo   1. Install from https://www.python.org/downloads/windows/
echo      and tick "Add python.exe to PATH" on the first installer screen.
echo   2. Or in a command prompt:   winget install -e --id Python.Python.3.12
echo   3. If Python is installed in another folder, tell ECU-ALM where it is:
echo        setx ECUALM_PYTHON "C:\path\to\python.exe"
echo  Then close this window and run run_windows.bat again.
goto :end
:venvfail
echo  [ERROR] Failed to create the virtual environment with %BASE%.
echo          Delete the .venv folder and try again.
goto :end
:pipfail
echo  [ERROR] pip install failed. See the messages above.
echo          Behind a company proxy, set it first in this window, for example:
echo            set HTTPS_PROXY=http://proxy.example.com:8080
echo          and run run_windows.bat again from the same window.
goto :end

:end
pause
