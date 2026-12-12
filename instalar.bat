@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Instalando Alertas Deptos (Mercado Libre) ===
where py >nul 2>nul
if errorlevel 1 (
  echo.
  echo Falta Python. Instalalo desde https://www.python.org/downloads/
  echo IMPORTANTE: marca la casilla "Add python.exe to PATH" y volve a correr este archivo.
  pause
  exit /b 1
)
py -m venv venv || (echo Error creando el entorno & pause & exit /b 1)
venv\Scripts\python -m pip install --upgrade pip
venv\Scripts\python -m pip install playwright || (echo Error instalando playwright & pause & exit /b 1)
venv\Scripts\python -m playwright install chromium || (echo Error instalando el navegador & pause & exit /b 1)
schtasks /Create /SC HOURLY /MO 2 /TN "AlertasDeptosMeLi" /TR "\"%~dp0ejecutar.bat\"" /F
echo.
echo Listo. La tarea "AlertasDeptosMeLi" corre cada 2 horas.
echo Siguiente paso: completar config.json y correr probar_telegram.bat
pause
