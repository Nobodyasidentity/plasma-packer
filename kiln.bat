@echo off
setlocal
set "KILN_PY=%~dp0.kiln\kiln.py"

where py >nul 2>nul
if not errorlevel 1 goto use_py
where python >nul 2>nul
if not errorlevel 1 goto use_python

echo kiln: Python 3 was not found. Install it from https://www.python.org/downloads/ 1>&2
exit /b 1

:use_py
py -3 "%KILN_PY%" %*
exit /b %ERRORLEVEL%

:use_python
python "%KILN_PY%" %*
exit /b %ERRORLEVEL%
