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

rem ==== 1. Python ====
rem An existing virtual environment is used as it is.
if not exist "%PY%" goto :findpython
"%PY%" -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 3)" >nul 2>&1
if not errorlevel 1 goto :venvok
echo  The .venv folder no longer works - Python was moved, updated or removed.
echo  Recreating it...
rmdir /s /q "%VENV%"

:findpython
echo  Looking for Python 3.9 or newer...
rem A Python chosen by the user:  setx ECUALM_PYTHON "C:\...\python.exe"
if not defined ECUALM_PYTHON goto :try_path
set "EP=%ECUALM_PYTHON:"=%"
set CAND="%EP%"
call :check
if defined BASE goto :found
echo  ECUALM_PYTHON does not point to Python 3.9 or newer: %EP%

:try_path
rem The py launcher, then python / python3 on PATH.
set CAND=py -3
call :check
if defined BASE goto :found
set CAND=python
call :check
if defined BASE goto :found
set CAND=python3
call :check
if defined BASE goto :found

rem The usual install folders, for a Python that is not on PATH.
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
rem ==== 2. Libraries ====
rem Installed on first run, and again whenever requirements.txt changed (after git pull).
rem The program itself runs from this folder and is not installed as a package -
rem that keeps old pip working (pip before 21.3 cannot do "pip install -e" without setup.py).
"%PY%" -c "import docx, pdfplumber, pymupdf, openpyxl, PIL" >nul 2>&1
if errorlevel 1 goto :install
fc /b "%~dp0requirements.txt" "%VENV%\requirements.installed" >nul 2>&1
if errorlevel 1 goto :install
goto :installed

:install
set "PIPLOG=%VENV%\pip-install.log"
set "WHEELS=%~dp0wheels"
set "WZIP=%~dp0ecualm-wheels-win64.zip"
set "PIPQ=--disable-pip-version-check --no-input"
rem A certificate bundle made on an earlier run (company HTTPS inspection) is used again.
if exist "%VENV%\ca-bundle.pem" set "PIP_CERT=%VENV%\ca-bundle.pem"
rem a. Offline bundle next to this file, for networks that block pypi.org.
if exist "%WHEELS%\*.whl" goto :offline
if not exist "%WZIP%" goto :online
echo  Unpacking ecualm-wheels-win64.zip ...
powershell -NoProfile -Command "Expand-Archive -LiteralPath $env:WZIP -DestinationPath $env:WHEELS -Force"
if not exist "%WHEELS%\*.whl" goto :online
:offline
echo  Installing libraries from the offline bundle - no internet needed...
"%PY%" -m pip install %PIPQ% -q --no-index --find-links "%WHEELS%" --upgrade pip >nul 2>&1
"%PY%" -m pip install %PIPQ% --no-index --find-links "%WHEELS%" -r "%~dp0requirements.txt" > "%PIPLOG%" 2>&1
if not errorlevel 1 goto :pipok
echo  The offline bundle does not match this version - trying the internet instead...

:online
rem b. From pypi.org.
set "TRIED_CA="
set "TRIED_PROXY="
echo  Installing libraries - first run or after an update, takes a few minutes...
:pipretry
"%PY%" -m pip install %PIPQ% -q --retries 0 --timeout 10 --upgrade pip >nul 2>&1
"%PY%" -m pip install %PIPQ% --retries 2 --timeout 30 -r "%~dp0requirements.txt" > "%PIPLOG%" 2>&1
if not errorlevel 1 goto :pipok
rem c. HTTPS inspection: trust what Windows trusts, with certificate checks still on.
if defined TRIED_CA goto :tryproxy
findstr /i /c:"CERTIFICATE_VERIFY_FAILED" /c:"SSLError" /c:"SSL:" "%PIPLOG%" >nul 2>&1
if errorlevel 1 goto :tryproxy
set "TRIED_CA=1"
echo  pip does not trust the certificate of pypi.org - the company network inspects HTTPS.
echo  Adding the certificates this PC trusts to pip. Certificate checks stay on...
"%PY%" -I "%~dp0ecualm\winca.py" "%VENV%\ca-bundle.pem"
if errorlevel 1 goto :pipfail
set "PIP_CERT=%VENV%\ca-bundle.pem"
goto :pipretry
:tryproxy
rem d. Company proxy: pip does not read proxy auto-configuration, Windows does.
if defined TRIED_PROXY goto :pipfail
if defined HTTPS_PROXY goto :pipfail
findstr /i /c:"ProxyError" /c:"Max retries" /c:"Could not fetch" /c:"ConnectTimeout" /c:"NewConnectionError" /c:"getaddrinfo" /c:"Temporary failure" /c:"No matching distribution" /c:"Network is unreachable" /c:"timed out" "%PIPLOG%" >nul 2>&1
if errorlevel 1 goto :pipfail
set "TRIED_PROXY=1"
set "SYSPROXY="
for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "$u=[Uri]'https://pypi.org/simple/'; $p=[System.Net.WebRequest]::GetSystemWebProxy().GetProxy($u); if ($p.Host -ne $u.Host) { $p.GetLeftPart([UriPartial]::Authority) }"`) do set "SYSPROXY=%%P"
if not defined SYSPROXY goto :pipfail
echo  pypi.org was not reachable directly. Trying the Windows proxy setting: %SYSPROXY%
set "HTTPS_PROXY=%SYSPROXY%"
set "HTTP_PROXY=%SYSPROXY%"
goto :pipretry

:pipok
copy /y "%~dp0requirements.txt" "%VENV%\requirements.installed" >nul
:installed
echo  Libraries OK

rem ==== 3. Start the server and open the browser ====
echo.
echo  Server: http://localhost:8765
echo  Press Ctrl+C to stop.
echo.
start "" cmd /c "timeout /t 3 /nobreak >nul & start http://localhost:8765"
"%PY%" -m ecualm serve --host 127.0.0.1 --port 8765
goto :end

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
echo.
echo  [ERROR] Installing the libraries failed. Last lines from pip:
echo  ----------------------------------------------------------------
powershell -NoProfile -Command "Get-Content -LiteralPath $env:PIPLOG -Tail 15" 2>nul || type "%PIPLOG%"
echo  ----------------------------------------------------------------
findstr /i /c:"CERTIFICATE_VERIFY_FAILED" /c:"SSLError" /c:"SSL:" "%PIPLOG%" >nul 2>&1
if not errorlevel 1 goto :pipssl
findstr /i /c:"ProxyError" /c:"Max retries" /c:"Could not fetch" /c:"ConnectTimeout" /c:"NewConnectionError" /c:"getaddrinfo" /c:"Temporary failure" /c:"No matching distribution" /c:"Network is unreachable" /c:"timed out" "%PIPLOG%" >nul 2>&1
if not errorlevel 1 goto :pipnet
echo  Full log: %PIPLOG%
echo  Please send the lines above to whoever maintains ECU-ALM.
goto :end

:pipnet
echo  pip could not reach the package server pypi.org - a company network usually blocks it.
echo  Easiest fix: put the offline bundle  ecualm-wheels-win64.zip  in this folder,
echo  next to run_windows.bat, and run run_windows.bat again. No internet is needed then.
echo  Or, if IT gives you a proxy address, set it in this window and run again:
echo      set HTTPS_PROXY=http://proxy-address:port
echo      run_windows.bat
goto :end

:pipssl
echo  pip still does not trust the certificate of pypi.org, even with the certificates of this PC.
echo  The company's inspection certificate is probably not installed in Windows. Either:
echo   - put the offline bundle  ecualm-wheels-win64.zip  in this folder and run again, or
echo   - ask IT for the company root certificate in PEM form, append it to
echo       %VENV%\ca-bundle.pem
echo     and run run_windows.bat again. Certificate checks stay on either way.
goto :end

:end
pause
