@echo off
rem Build the YingTao external ERP connector for Windows (see build_connector.sh for macOS).
rem Output: tools\erp-connectors\yingtao\windows\yingtao-connector\  (pick yingtao-connector.exe in the main app)
rem Requires Python 3.8 x64 (last version that runs on Win7) and: pip install pyinstaller==5.13.2
rem Usage (from repo root): scripts\erp_yingtao\build_connector.bat
setlocal
set HERE=%~dp0
set ROOT=%HERE%..\..
set OUT=%ROOT%\tools\erp-connectors\yingtao\windows
set WORK=%TEMP%\yingtao-connector-build

python -m unittest discover -s "%HERE%." -p "test_yingtao_connector.py" || exit /b 1

if exist "%WORK%" rmdir /s /q "%WORK%"
pyinstaller --noconfirm --clean --onedir --console --name yingtao-connector ^
    --paths "%HERE%." ^
    --add-data "%HERE%yingtao_icon.png;." ^
    --distpath "%WORK%\dist" --workpath "%WORK%\build" --specpath "%WORK%" ^
    "%HERE%yingtao_connector.py" || exit /b 1

if exist "%OUT%\yingtao-connector" rmdir /s /q "%OUT%\yingtao-connector"
if not exist "%OUT%" mkdir "%OUT%"
xcopy /e /i /q "%WORK%\dist\yingtao-connector" "%OUT%\yingtao-connector" || exit /b 1
if exist "%HERE%__pycache__" rmdir /s /q "%HERE%__pycache__"
rmdir /s /q "%WORK%"
echo done: %OUT%\yingtao-connector
