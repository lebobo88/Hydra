@echo off
rem hydra.cmd -- bare `hydra` launcher for Windows cmd (W3.3, Hydra#96).
rem Root order: HYDRA_ROOT, then the ..\..\.. script anchor, then %AIAPP_BASE%\Hydra.
rem Reserved first argument: --launcher-root (print the resolved root, exit 0).
setlocal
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

set "PYCMD="
if defined HYDRA_PYTHON goto :use_env_py
python -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)" >nul 2>&1
if not errorlevel 1 set "PYCMD=python"
if defined PYCMD goto :have_py
python3 -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)" >nul 2>&1
if not errorlevel 1 set "PYCMD=python3"
if defined PYCMD goto :have_py
py -3 -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 11) else 1)" >nul 2>&1
if not errorlevel 1 set "PYCMD=py -3"
if defined PYCMD goto :have_py
echo hydra: no Python 3.11 or newer found; set HYDRA_PYTHON 1>&2
exit /b 127

:use_env_py
set PYCMD="%HYDRA_PYTHON%"
goto :have_py

:print_root
echo %HROOT%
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
