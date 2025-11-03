@echo off
setlocal EnableExtensions EnableDelayedExpansion

REM Resolve Python (prefer local venv)
set "SCRIPT_DIR=%~dp0"
set "VENV_PY=%SCRIPT_DIR%.venv\Scripts\python.exe"
if exist "%VENV_PY%" (
  set "PY=%VENV_PY%"
) else (
  set "PY=python"
)

if "%~1"=="" (
  echo Drag and drop one or more .sql files and/or folders onto this .bat
  echo Or run:
  echo   %~nx0  path\to\file1.sql  path\to\file2.sql  path\to\folder
  echo.
  echo Single file(s) -> outputs to ^<same folder^\output^\^>^<name^>_out.xlsx
  echo Folder(s)     -> outputs to ^<folder^\output^\^> for each .sql inside (non-recursive)
  pause
  exit /b 1
)

for %%A in (%*) do (
  if exist "%%~fA\NUL" (
    REM It's a folder (non-recursive). Add --recursive below if you want recursion.
    echo [FOLDER] %%~fA
    "%PY%" "%SCRIPT_DIR%extract_sql_structure.py" --folder "%%~fA" --dialect teradata
  ) else (
    REM It's a file
    if /I not "%%~xA"==".sql" (
      echo [SKIP] Not a .sql file: %%~fA
    ) else (
      set "DIR=%%~dpA"
      set "BASE=%%~nA"
      set "OUTDIR=!DIR!output"
      if not exist "!OUTDIR!" mkdir "!OUTDIR!" >nul 2>&1
      echo [FILE ] %%~fA
      "%PY%" "%SCRIPT_DIR%extract_sql_structure.py" "%%~fA" --dialect teradata --excel "!OUTDIR!\!BASE!_out.xlsx"
    )
  )
)

echo.
echo Done.
pause