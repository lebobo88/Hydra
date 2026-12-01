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
rem a file, whatever %1 holds. The file is matched with FIXED, literal findstr patterns
rem only, so the argument text is never a pattern and never part of a command line.
rem The file lives in a private directory this call created itself with mkdir (atomic:
rem it fails if the path exists), so it can never truncate or delete another call's
rem files. ARGSTATE: root | other (capture verified, not the reserved arg) | unknown
rem (TEMP unusable) | failed (capture missing). unknown/failed are NOT treated as
rem "not --launcher-root": the Python side below still recognises it, and with no
rem interpreter the launcher exits 126 with a fixed message.
set "ARGSTATE=unknown"
call :alloc_dir
set "ARGDIR=%ALLOCDIR%"
if not defined ARGDIR goto :arg_done
rem ---- capture, match and cleanup: ONE block, no goto/exit between them. The only
rem ---- remaining window is Ctrl+C or a kill during the capture, which batch cannot trap.
set "OLDPROMPT=%PROMPT%"
for %%a in (1) do (
  >"%ARGDIR%\arg.txt" (
    prompt $G
    @echo on
    for %%b in (1) do rem ##HYDRAARG##%1##HYDRAEND##
    @echo off
  )
)
set "PROMPT=%OLDPROMPT%"
set "ARGSTATE=failed"
findstr /r /c:"^>rem ##HYDRAARG##.*##HYDRAEND## *$" "%ARGDIR%\arg.txt" >nul 2>&1 && set "ARGSTATE=other"
findstr /r /c:"^>rem ##HYDRAARG##--launcher-root##HYDRAEND## *$" "%ARGDIR%\arg.txt" >nul 2>&1 && set "ARGSTATE=root"
findstr /r /c:"^>rem ##HYDRAARG##\"--launcher-root\"##HYDRAEND## *$" "%ARGDIR%\arg.txt" >nul 2>&1 && set "ARGSTATE=root"
set "RMDIR=%ARGDIR%"
call :rm_owned
set "ARGDIR="
:arg_done
if "%ARGSTATE%"=="root" goto :print_root

rem An interpreter is accepted only if the probe EXITS 0 AND its whole output is the
rem single line HYDRA_PY_OK (a stub that exits 0 silently, or prints the sentinel and
rem exits nonzero, is rejected). Output goes to a file in a private directory and is
rem checked with findstr so interpreter output is never placed in parsed command text.
set "PYCMD="
if defined HYDRA_PYTHON goto :use_env_py
call :alloc_dir
set "PROBEDIR=%ALLOCDIR%"
if not defined PROBEDIR goto :probe_unusable
set "PROBEF=%PROBEDIR%\probe.txt"
set "CAND=python"
call :probe
set "CAND=python3"
call :probe
set "CAND=py -3"
call :probe
set "RMDIR=%PROBEDIR%"
call :rm_owned
set "PROBEDIR="
if defined PYCMD goto :have_py
if "%ARGSTATE%"=="other" goto :no_python
echo hydra: cannot inspect arguments (TEMP unusable) and no Python 3.11+ found 1>&2
exit /b 126
:no_python
echo hydra: no Python 3.11 or newer found; set HYDRA_PYTHON 1>&2
exit /b 127

:probe_unusable
if "%ARGSTATE%"=="other" goto :tmp_msg
echo hydra: cannot inspect arguments (TEMP unusable) and no Python 3.11+ found 1>&2
exit /b 126
:tmp_msg
echo hydra: temporary directory unusable; cannot probe for Python 3.11+; set HYDRA_PYTHON 1>&2
exit /b 126

:alloc_dir
rem Exclusive allocation: mkdir fails if the path exists, so a directory is only ever
rem ours. Bounded retries; ALLOCDIR is empty on failure.
set "ALLOCDIR="
if not exist "%TEMP%\" exit /b 1
set "TRIES=0"
:alloc_loop
set /a TRIES+=1
if %TRIES% GTR 20 exit /b 1
set "TRYDIR=%TEMP%\hydra-launch-%RANDOM%-%RANDOM%-%RANDOM%"
mkdir "%TRYDIR%" >nul 2>&1 && set "ALLOCDIR=%TRYDIR%"
if defined ALLOCDIR exit /b 0
goto :alloc_loop

:rm_owned
rem Remove a directory this call created (exclusive via mkdir). Success is rd's own exit
rem status, NOT "does the name exist": a concurrent call may legitimately have re-created
rem the same name, so existence of the name proves nothing about our directory. A failing
rem rd is retried a bounded number of times; failure is reported on stderr with a fixed
rem message that never contains an argument.
set "RMTRY=0"
:rm_retry
rd /s /q "%RMDIR%" >nul 2>&1 && exit /b 0
if not exist "%RMDIR%\" exit /b 0
set /a RMTRY+=1
if %RMTRY% GTR 4 goto :rm_fail
ping -n 2 127.0.0.1 >nul
goto :rm_retry
:rm_fail
echo hydra: warning: could not remove temporary directory 1>&2
exit /b 0

:probe
if defined PYCMD exit /b 0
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
rem (runpy, alter_sys); it also prints the root for --launcher-root
rem (a safety net: the REM-trick check above recognises both the bare and the quoted
rem form, but is skipped when TEMP is unusable).
set "_HYDRA_LAUNCHER_ROOT=%HROOT%"
if defined PYTHONPATH goto :ext_pp
set "PYTHONPATH=%HROOT%"
goto :run
:ext_pp
set "PYTHONPATH=%HROOT%;%PYTHONPATH%"
:run
%PYCMD% -c "import os, sys, runpy; print(os.environ['_HYDRA_LAUNCHER_ROOT']) if sys.argv[1:2] == ['--launcher-root'] else runpy.run_module('hydra_core.cli', run_name='__main__', alter_sys=True)" %*
exit /b %ERRORLEVEL%
