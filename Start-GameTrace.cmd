@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "LAB=artifacts\route-b-20261222"
set "PYTHONPATH=%CD%\src;%CD%"
set "TEMP=%CD%\%LAB%\tmp"
set "TMP=%TEMP%"
set "TMPDIR=%TEMP%"
if not exist "%LAB%\labenv\Scripts\python.exe" goto missing
if not exist "%LAB%\mysql84\mysql-8.4.13.1-winx64\bin\mysqld.exe" goto missing
if not exist "%TEMP%" mkdir "%TEMP%"
pushd "%LAB%" || exit /b 1
"labenv\Scripts\python.exe" -B -X utf8 -m gametrace.lab serve --workspace . --reports "..\self-test-20261222\reports" --mysqld "mysql84\mysql-8.4.13.1-winx64\bin\mysqld.exe" --port 0 --open-browser
set "RC=%ERRORLEVEL%"
popd
if not "%RC%"=="0" pause
popd
exit /b %RC%

:missing
echo Local lab files missing. See docs\REWARD_LAB.md
pause
popd
exit /b 1
