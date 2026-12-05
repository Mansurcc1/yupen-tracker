@echo off
setlocal
pushd "%~dp0"
python build.py
if errorlevel 1 (
  echo Could not build the preview. Python 3.11 or later is required.
  pause
  popd
  exit /b 1
)
start "" "%CD%\site\index.html"
popd
