@echo off
rem Double-click to start. First run downloads the pinned packages in launcher\windows-*.lock.
rem With arguments: command line mode, same options as src\cfgmerge.py.
rem Keep this file ASCII with CRLF line ends; Chinese messages live in launcher\*.txt.
setlocal
if not "%~1"=="" goto setup
title cfgMergeTool
chcp 65001 >nul
:setup
set "APP=%~dp0"
set "SYS=%SystemRoot%\System32"
set "GITDIR="

call :locate windows-x86_64 python\python.exe
if not exist "%DIR%\python\python.exe" call :install first-run.txt python\python.exe
if not exist "%DIR%\python\python.exe" goto fail
set "PY=%DIR%\python"

rem git: the installed one, else a portable copy only this tool uses
"%SYS%\where.exe" git >nul 2>nul
if not errorlevel 1 goto run
for %%d in ("%ProgramFiles%\Git\cmd" "%LOCALAPPDATA%\Programs\Git\cmd") do if exist "%%~d\git.exe" set "GITDIR=%%~d"
if defined GITDIR goto addgit
call :locate windows-git git\cmd\git.exe
if not exist "%DIR%\git\cmd\git.exe" call :install first-git.txt git\cmd\git.exe
if not exist "%DIR%\git\cmd\git.exe" goto nogit
set "GITDIR=%DIR%\git\cmd"
:addgit
set "PATH=%PATH%;%GITDIR%"
goto run
:nogit
type "%APP%launcher\no-git.txt"
if "%~1"=="" pause

:run
if not "%~1"=="" goto cli
start "" "%PY%\pythonw.exe" -s -E "%APP%cfgmerge.pyw"
exit /b 0
:cli
"%PY%\python.exe" -s -E "%APP%src\cfgmerge_app.py" %*
exit /b %ERRORLEVEL%

:fail
echo.
type "%APP%launcher\failed.txt"
if "%~1"=="" pause
exit /b 1

rem %1 lock name, %2 a file it provides: sets LOCK, BASE and DIR
:locate
set "LOCK=%APP%launcher\%1.lock"
set "ID="
for /f "usebackq tokens=1,2" %%a in ("%LOCK%") do if "%%a"=="id" set "ID=%%b"
set "BASE=%APP%.runtime"
set "DIR=%BASE%\%ID%"
if exist "%DIR%\%2" exit /b 0
md "%BASE%" 2>nul
set "T=%BASE%\tmp-%RANDOM%%RANDOM%"
md "%T%" 2>nul
if exist "%T%\" exit /b 0
set "BASE=%LOCALAPPDATA%\cfgMergeTool"
set "DIR=%BASE%\%ID%"
if exist "%DIR%\%2" exit /b 0
set "T=%BASE%\tmp-%RANDOM%%RANDOM%"
md "%T%"
exit /b 0

rem %1 message, %2 a file it provides: downloads into T, then moves it to DIR
:install
if not exist "%T%\" exit /b 1
type "%APP%launcher\%1" >&2
if not exist "%SYS%\curl.exe" goto installed
if not exist "%SYS%\tar.exe" goto installed
pushd "%T%"
for /f "usebackq skip=1 tokens=1-5" %%a in ("%LOCK%") do call :get %%a %%b "%%c" "%%d" "%%e"
if exist failed goto unpacked
if exist python.tar.gz "%SYS%\tar.exe" -xzf python.tar.gz
if exist python\python.exe set "PY=%T%\python"
"%PY%\python.exe" -I "%APP%launcher\setup.py" . >&2
if errorlevel 1 echo x>failed
:unpacked
popd
if exist "%T%\failed" goto installed
rem A virus scanner may still hold new files for a moment, so retry the move.
for /l %%i in (1,1,10) do if not exist "%DIR%\%2" (
  move "%T%" "%DIR%" >nul 2>nul
  if exist "%T%\" "%SYS%\ping.exe" -n 2 127.0.0.1 >nul
)
:installed
if exist "%T%\" rd /s /q "%T%"
exit /b 0

:get
if exist failed exit /b 1
echo   %1 >&2
call :try %1 %2 %3
if not exist %1.ok call :try %1 %2 %4
if not exist %1.ok call :try %1 %2 %5
if not exist %1.ok echo x>failed
exit /b 0

:try
"%SYS%\curl.exe" -fL --progress-bar --ssl-no-revoke --connect-timeout 10 --speed-limit 10000 --speed-time 20 -o %1 %3
if errorlevel 1 exit /b 1
"%SYS%\certutil.exe" -hashfile %1 SHA256 >hash.txt 2>nul
for /f %%h in (hash.txt) do if /i "%%h"=="%2" echo x>%1.ok
exit /b 0
