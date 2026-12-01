@echo off
rem hydra.cmd -- bare `hydra` launcher for Windows cmd (W3.3, Hydra#96).
rem Root order: HYDRA_ROOT, then the ..\..\.. script anchor, then %AIAPP_BASE%\Hydra.
rem Reserved first argument: --launcher-root (print the resolved root, exit 0).
rem Delayed expansion is forced OFF so `!` in paths/arguments is never rewritten,
rem even when this script is started from `cmd /V:ON`.
setlocal EnableExtensions DisableDelayedExpansion
set "HROOT="
if defined HYDRA_ROOT if exist "%HYDRA_ROOT%\hydra_core\cli.py" set "HROOT=%HYDRA_ROOT%"
if defined HROOT goto :have_root
for %%I in ("%~dp0..\..\..") do set "ANCHOR=%%~fI"
if exist "%ANCHOR%\hydra_core\cli.py" set "HROOT=%ANCHOR%"
if defined HROOT goto :have_root
if defined AIAPP_BASE if exist "%AIAPP_BASE%\Hydra\hydra_core\cli.py" set "HROOT=%AIAPP_BASE%\Hydra"
if defined HROOT goto :have_root
echo hydra: cannot locate the Hydra checkout; set HYDRA_ROOT 1>&2
exit /b 127

:have_root
if /i "%~1"=="--launcher-root" goto :print_root

rem An interpreter is accepted only if it RUNS the probe and prints the sentinel
rem HYDRA_PY_OK (a stub that merely exits 0, e.g. the Store python3 shim, fails).
set "PYCMD="
if defined HYDRA_PYTHON goto :use_env_py
python -c "import sys; sys.exit(1) if sys.version_info[:2] < (3, 11) else print('HYDRA_PY_OK')" 2>nul | findstr /x /c:HYDRA_PY_OK >nul 2>&1
if not errorlevel 1 set "PYCMD=python"
if defined PYCMD goto :have_py
python3 -c "import sys; sys.exit(1) if sys.version_info[:2] < (3, 11) else print('HYDRA_PY_OK')" 2>nul | findstr /x /c:HYDRA_PY_OK >nul 2>&1
if not errorlevel 1 set "PYCMD=python3"
if defined PYCMD goto :have_py
py -3 -c "import sys; sys.exit(1) if sys.version_info[:2] < (3, 11) else print('HYDRA_PY_OK')" 2>nul | findstr /x /c:HYDRA_PY_OK >nul 2>&1
if not errorlevel 1 set "PYCMD=py -3"
if defined PYCMD goto :have_py
echo hydra: no Python 3.11 or newer found; set HYDRA_PYTHON 1>&2
exit /b 127

:use_env_py
set "PYCMD="%HYDRA_PYTHON%""
goto :have_py

:print_root
rem A for-variable is substituted after special-character parsing, so & ^ ! ( ) in
rem the path are printed literally and never executed.
for %%I in ("%HROOT%") do echo(%%~I
exit /b 0

:have_py
if defined PYTHONPATH goto :ext_pp
set "PYTHONPATH=%HROOT%"
goto :run
:ext_pp
set "PYTHONPATH=%HROOT%;%PYTHONPATH%"
:run
%PYCMD% -m hydra_core.cli %*
exit /b %ERRORLEVEL%
