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
if not defined TEMP set "TEMP=%CD%"

rem Reserved first argument, detected BEFORE interpreter selection and WITHOUT ever
rem placing %1 / %~1 / %* in executed or compared command text (jeb's REM trick):
rem with echo on, `rem ##HYDRAARG##%1##HYDRAEND##` is only ECHOED (never executed) into
rem a temp file, whatever %1 holds. The file is then matched with findstr, so the
rem argument text is never expanded into any command line.
set "OLDPROMPT=%PROMPT%"
set "ARGF=%TEMP%\hydra-arg-%RANDOM%%RANDOM%.tmp"
for %%a in (1) do (
  >"%ARGF%" (
    prompt $G
    @echo on
    for %%b in (1) do rem ##HYDRAARG##%1##HYDRAEND##
    @echo off
  )
)
set "PROMPT=%OLDPROMPT%"
findstr /r /c:"^>rem ##HYDRAARG##--launcher-root##HYDRAEND## *$" "%ARGF%" >nul 2>&1
set "ISROOT=%ERRORLEVEL%"
del "%ARGF%" >nul 2>&1
if "%ISROOT%"=="0" goto :print_root

set "PROBEF=%TEMP%\hydra-probe-%RANDOM%%RANDOM%.txt"

rem An interpreter is accepted only if the probe EXITS 0 AND its whole output is the
rem single line HYDRA_PY_OK (a stub that exits 0 silently, or prints the sentinel and
rem exits nonzero, is rejected). Output goes to a temp file and is checked with findstr
rem so interpreter output is never placed in parsed command text.
set "PYCMD="
if defined HYDRA_PYTHON goto :use_env_py
set "CAND=python"
call :probe
if defined PYCMD goto :have_py
set "CAND=python3"
call :probe
if defined PYCMD goto :have_py
set "CAND=py -3"
call :probe
if defined PYCMD goto :have_py
echo hydra: no Python 3.11 or newer found; set HYDRA_PYTHON 1>&2
exit /b 127

:probe
call %CAND% -c "import sys; sys.exit(1) if sys.version_info[:2] < (3, 11) else print('HYDRA_PY_OK')" >"%PROBEF%" 2>nul
set "PRC=%ERRORLEVEL%"
if not "%PRC%"=="0" goto :probe_end
findstr /x /c:HYDRA_PY_OK "%PROBEF%" >nul 2>&1
if errorlevel 1 goto :probe_end
findstr /v /x /c:HYDRA_PY_OK "%PROBEF%" >nul 2>&1
if not errorlevel 1 goto :probe_end
set "PYCMD=%CAND%"
:probe_end
del "%PROBEF%" >nul 2>&1
exit /b 0

:use_env_py
set "PYCMD="%HYDRA_PYTHON%""
goto :have_py

:print_root
rem A for-variable is substituted after special-character parsing, so & ^ ! ( ) % in
rem the path are printed literally and never executed or re-parsed.
for %%I in ("%HROOT%") do echo(%%~I
exit /b 0

:have_py
rem %1 / %~1 are never placed in an if/set/for comparison; arguments are only forwarded
rem via %*. The one interpreter call runs hydra_core.cli exactly like `-m hydra_core.cli`
rem (runpy, alter_sys); it also prints the root for a quoted "--launcher-root" argument
rem (the REM-trick check above sees the quotes and does not match that form).
set "_HYDRA_LAUNCHER_ROOT=%HROOT%"
if defined PYTHONPATH goto :ext_pp
set "PYTHONPATH=%HROOT%"
goto :run
:ext_pp
set "PYTHONPATH=%HROOT%;%PYTHONPATH%"
:run
%PYCMD% -c "import os, sys, runpy; print(os.environ['_HYDRA_LAUNCHER_ROOT']) if sys.argv[1:2] == ['--launcher-root'] else runpy.run_module('hydra_core.cli', run_name='__main__', alter_sys=True)" %*
exit /b %ERRORLEVEL%
