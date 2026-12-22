@echo off
rem Refusing stand-in for claude, first on the test suite's PATH (Hydra#246).
setlocal EnableDelayedExpansion
set "vg=refused to start vendor CLI 'claude' through the PATH stand-in (cwd='!CD!') under the test suite; give the test a fake, or mark it live_daemon"
if defined HYDRA_TEST_VENDOR_LOG >>"!HYDRA_TEST_VENDOR_LOG!" echo stand-in	!vg!
>&2 echo vendor guard: !vg!
exit /b 97
