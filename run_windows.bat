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
)
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000
