@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "NEGI_SCRIPT_DIR=%SCRIPT_DIR%"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $root=$env:NEGI_SCRIPT_DIR; $p=Join-Path $root '.g3ku\update-transaction.json'; if(Test-Path -LiteralPath $p){$r=Get-Content -LiteralPath $p -Raw | ConvertFrom-Json; if(@('prepared','rebuilding','rollback_pending') -contains [string]$r.status){if($r.rollback_helper_started){exit 75}; & $r.rollback_script -Dir $root -RollbackTransaction $r.id -NoStart; if($LASTEXITCODE -ne 0){exit 1}}}}"
if errorlevel 1 exit /b 1
set "BOOTSTRAP=%SCRIPT_DIR%negi_bootstrap.py"
set "VENV_PYTHON=%SCRIPT_DIR%.venv\Scripts\python.exe"

if not exist "%BOOTSTRAP%" (
  echo [negi] Missing bootstrap script: %BOOTSTRAP%
  exit /b 1
)

rem Same probe as negi.cmd: existence is not enough - a venv whose base interpreter
rem moved still has python.exe on disk but dies before running any code.
if exist "%VENV_PYTHON%" (
  "%VENV_PYTHON%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
  if not errorlevel 1 goto run_venv_python
)

where py >nul 2>nul
if %ERRORLEVEL%==0 goto run_py_launcher

where python >nul 2>nul
if %ERRORLEVEL%==0 goto run_python_path

echo [negi] Python not found. Install Python or create a local .venv first.
exit /b 1

:run_venv_python
"%VENV_PYTHON%" "%BOOTSTRAP%" web --supervise %*
exit /b %ERRORLEVEL%

:run_py_launcher
py -3 "%BOOTSTRAP%" web --supervise %*
exit /b %ERRORLEVEL%

:run_python_path
python "%BOOTSTRAP%" web --supervise %*
exit /b %ERRORLEVEL%