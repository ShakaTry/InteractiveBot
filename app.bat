@echo off
REM Ouvre l'application du bot (sans fenetre de console).
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" app.py
