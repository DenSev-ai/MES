@echo off
rem MES: запуск локального приложения (127.0.0.1, порт из app/config.py)
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [MES] Создание виртуального окружения...
    python -m venv .venv
    if errorlevel 1 goto error
)

echo [MES] Проверка зависимостей...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 goto error

echo [MES] Запуск. Откройте http://127.0.0.1:8765
".venv\Scripts\python.exe" run_mes.py
goto end

:error
echo [MES] Ошибка запуска. Проверьте наличие Python 3.12 и доступ к каталогу проекта.
pause

:end
