@echo off
cd /d "%~dp0"
if not exist .env (
  copy .env.example .env >nul
  echo Foi criado o arquivo .env. Altere ADMIN_PASSWORD antes de continuar.
  start notepad .env
  echo Salve o arquivo e execute run_windows.bat novamente.
  pause
  exit /b 0
)
if not exist .venv\Scripts\python.exe (
  py -3 -m venv .venv
  if exist .venv\.requirements.stamp del .venv\.requirements.stamp
)
rem Instala as dependencias somente quando requirements.txt mudar.
set NEED_INSTALL=1
if exist .venv\.requirements.stamp (
  fc /b requirements.txt .venv\.requirements.stamp >nul 2>&1 && set NEED_INSTALL=0
)
if "%NEED_INSTALL%"=="1" (
  .venv\Scripts\python.exe -m pip install --upgrade pip
  .venv\Scripts\python.exe -m pip install -r requirements.txt && copy /y requirements.txt .venv\.requirements.stamp >nul
)
.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000
