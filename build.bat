@echo off
setlocal enabledelayedexpansion

cd /d "%~dp0"

set "DO_INSTALL=0"
if /I "%~1"=="--install" set "DO_INSTALL=1"

echo ==================================================
echo   Building hang-glider standalone executable
echo ==================================================

set "PYTHON_EXE=python"
if exist ".venv\Scripts\python.exe" (
    set "PYTHON_EXE=.venv\Scripts\python.exe"
)

echo Using Python: %PYTHON_EXE%
"%PYTHON_EXE%" --version
if errorlevel 1 (
    echo [ERROR] Python was not found. Activate your virtual environment or install Python 3.10+.
    exit /b 1
)

"%PYTHON_EXE%" -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] PyInstaller is not installed. Run: "%PYTHON_EXE%" -m pip install -r requirements.txt
    exit /b 1
)

echo.
echo Cleaning previous PyInstaller artifacts...
if exist "build" rmdir /s /q "build"
if exist "dist\hang-glider.exe" del /f /q "dist\hang-glider.exe"

echo.
echo Running PyInstaller (--onefile --noconsole)...
"%PYTHON_EXE%" -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onefile ^
    --noconsole ^
    --uac-admin ^
    --name "hang-glider" ^
    --icon "assets\hang-glider.ico" ^
    --paths "." ^
    --collect-binaries vosk ^
    --collect-data vosk ^
    --collect-binaries _sounddevice_data ^
    --hidden-import vosk ^
    --hidden-import sounddevice ^
    --hidden-import winsound ^
    --hidden-import tkinter ^
    --hidden-import tkinter.ttk ^
    --hidden-import pystray._win32 ^
    --hidden-import pynput.keyboard._win32 ^
    --hidden-import pynput.mouse._win32 ^
    src\main.py

if errorlevel 1 (
    echo.
    echo [ERROR] Build failed. Check the PyInstaller output above.
    exit /b 1
)

if exist "config.json" (
    if not exist "dist\config.json" (
        copy /y "config.json" "dist\config.json" >nul
    )
)

echo.
echo ==================================================
echo   Build succeeded.
echo   Executable : dist\hang-glider.exe
echo   Config     : dist\config.json
echo ==================================================

if "%DO_INSTALL%"=="1" (
    echo.
    echo Installing hang-glider for the current Windows user...
    set "INSTALL_DIR=%LOCALAPPDATA%\Programs\hang-glider"
    if not exist "!INSTALL_DIR!" mkdir "!INSTALL_DIR!"

    copy /y "dist\hang-glider.exe" "!INSTALL_DIR!\hang-glider.exe" >nul
    if errorlevel 1 (
        echo [ERROR] Could not copy hang-glider.exe. Close any running Hang Glider instance and retry.
        exit /b 1
    )

    if not exist "!INSTALL_DIR!\config.json" (
        if exist "config.json" copy /y "config.json" "!INSTALL_DIR!\config.json" >nul
    )

    if exist "models\vosk-model-small-en-us-0.15" (
        if not exist "!INSTALL_DIR!\models\vosk-model-small-en-us-0.15" (
            echo Copying local Vosk model into !INSTALL_DIR!\models\...
            xcopy /e /i /q /y "models\vosk-model-small-en-us-0.15" "!INSTALL_DIR!\models\vosk-model-small-en-us-0.15" >nul
        )
    )

    set "HG_SHORTCUT_PATH=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Hang Glider.lnk"
    set "HG_TARGET_PATH=!INSTALL_DIR!\hang-glider.exe"
    set "HG_WORKING_DIR=!INSTALL_DIR!"
    powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -Command ^
        "$ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut($env:HG_SHORTCUT_PATH); $sc.TargetPath = $env:HG_TARGET_PATH; $sc.WorkingDirectory = $env:HG_WORKING_DIR; $sc.Description = 'Hang Glider - Local Wake-Word Launcher'; $sc.Save()"

    echo.
    echo ==================================================
    echo   Installed successfully.
    echo   Location   : !INSTALL_DIR!\hang-glider.exe
    echo   Start Menu : Hang Glider
    echo ==================================================
) else (
    echo.
    echo Tip: Run "build.bat --install" to install into %%LOCALAPPDATA%%\Programs\hang-glider
    echo      and add a Windows Start Menu shortcut.
)

echo.
echo Note: On first run, hang-glider.exe automatically downloads
echo       vosk-model-small-en-us-0.15 into its models\ folder if missing.

endlocal
exit /b 0
