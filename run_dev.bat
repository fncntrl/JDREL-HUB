@echo off
rem Modo de desenvolvimento: o servidor reinicia sozinho quando um arquivo .py muda.
rem Para uso normal, use run_windows.bat.
cd /d "%~dp0"
if not exist .env (
  copy .env.example .env >nul
  echo Foi criado o arquivo .env. Altere ADMIN_PASSWORD antes de continuar.
  start notepad .env
  echo Salve o arquivo e execute run_dev.bat novamente.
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
echo.
echo JDREL HUB em modo de desenvolvimento: http://127.0.0.1:8000
echo Alteracoes em arquivos .py reiniciam o servidor automaticamente.
echo Alteracoes no .env exigem fechar (Ctrl+C) e abrir de novo.
echo.
.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000 --reload
