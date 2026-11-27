@echo off
REM Build a single-file Windows .exe of the ramlimit GUI.
REM Run this in a normal Windows Command Prompt with Python 3.11+ installed.

python -m pip install --upgrade pyinstaller blenderui

pyinstaller --onefile --noconsole --name ramlimit-gui ^
    --collect-all blenderui ^
    --collect-all bui ^
    --hidden-import ramlimit_core ^
    --hidden-import ramlimit_win ^
    ramlimit_gui.py

echo.
echo Built: dist\ramlimit-gui.exe
echo To see errors instead of hiding them, rebuild without --noconsole.
