@echo off
setlocal
pushd "%~dp0"
title Yupen MA20 Tracker
where python >NUL 2>&1
if errorlevel 1 goto no_python
python -c "import sys; sys.exit(0 if sys.version_info >= (3,11,5) else 1)"
if errorlevel 1 goto no_python
if not exist ".venv\Scripts\python.exe" (
  python -m venv .venv
  if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" -c "import akshare,sys; sys.exit(0 if akshare.__version__ == '1.20.74' else 1)" >NUL 2>&1
if errorlevel 1 (
  echo Installing dependencies into the local virtual environment...
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 goto failed
)
echo Running offline tests...
".venv\Scripts\python.exe" -m unittest discover -s tests -p "test_*.py"
if errorlevel 1 goto failed
echo Fetching public daily market data. This can take several minutes...
".venv\Scripts\python.exe" fetch.py
set "FETCH_RESULT=%ERRORLEVEL%"
".venv\Scripts\python.exe" build.py
if errorlevel 1 goto failed
if not "%FETCH_RESULT%"=="0" echo WARNING: Update incomplete. Check missing, stale or cached data labels on the page.
start "" "%CD%\site\index.html"
popd
pause
exit /b %FETCH_RESULT%
:no_python
echo Python 3.11.5 or later is required. Python 3.12 is recommended. Enable Add Python to PATH.
popd
pause
exit /b 1
:failed
echo The operation failed. See the message above. Existing data has not been declared fresh.
popd
pause
exit /b 1
