@echo off
echo ============================================================
echo ShutCap test mode (dry run)
echo ============================================================
echo Your schedule plays on a fast clock in about 60 seconds.
echo All warnings show. The PC does NOT turn off.
echo Test mode does not change your real schedule or tonight's state.
echo ============================================================
cd /d "%~dp0"
rem The project venv has the packages; the system python usually does not.
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
"%PY%" shutcap\main.py --test-mode --debug
pause
