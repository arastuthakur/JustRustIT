@echo off
setlocal
set PYTHONPATH=%~dp0src;%PYTHONPATH%
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -m just_rust_it %*
    exit /b %ERRORLEVEL%
)
where uv >nul 2>&1
if %ERRORLEVEL%==0 (
    for /f "delims=" %%y in ('uv python find 2^>nul') do (
        if exist "%%y" (
            "%%y" -m just_rust_it %*
            exit /b %ERRORLEVEL%
        )
    )
)
for /f "delims=" %%p in ('where python 2^>nul') do (
    echo "%%p" | findstr /I "WindowsApps" >nul
    if errorlevel 1 (
        "%%p" -m just_rust_it %*
        exit /b %ERRORLEVEL%
    )
)
where node >nul 2>&1
if %ERRORLEVEL%==0 (
    node "%~dp0bin\just-rust-it.js" %*
    exit /b %ERRORLEVEL%
)
echo Error: Python 3.11+ is required to run just-rust-it. 1>&2
exit /b 1
