@echo off
setlocal EnableExtensions

cd /d "%~dp0"

set "PYTHON_CMD="
where py >nul 2>nul
if not errorlevel 1 (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
    if not errorlevel 1 set "PYTHON_CMD=py -3"
)

if "%PYTHON_CMD%"=="" (
    where python >nul 2>nul
    if not errorlevel 1 (
        python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
        if not errorlevel 1 set "PYTHON_CMD=python"
    )
)

if "%PYTHON_CMD%"=="" (
    echo Установите Python 3.11+ и отметьте Add Python to PATH
    pause
    exit /b 1
)

if not exist ".env" (
    copy ".env.windows.example" ".env" >nul
    start "" notepad ".env"
    echo Укажите REWARDS_DATA_DIR и запустите снова
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Создаю локальное Python-окружение .venv...
    %PYTHON_CMD% -m venv .venv
    if errorlevel 1 (
        echo Не удалось создать .venv
        pause
        exit /b 1
    )
)

echo Устанавливаю зависимости...
".venv\Scripts\python.exe" -m pip install -r "backend\requirements.txt"
if errorlevel 1 (
    echo Не удалось установить зависимости
    pause
    exit /b 1
)

echo Запускаю Fedorinov Rewards Web Preview...
".venv\Scripts\python.exe" "scripts\runtime_bootstrap.py" start --windows-bat --open-browser --wait
if errorlevel 1 (
    echo Не удалось запустить приложение. Подробности показаны выше.
    pause
    exit /b 1
)

echo Сервер остановлен.
pause
