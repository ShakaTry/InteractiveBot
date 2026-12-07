@echo off
REM Lance le bot (double-clic). Fermez la fenetre ou Ctrl+C pour arreter.
cd /d "%~dp0"
if not exist .venv (
  echo Creation de l'environnement Python...
  py -3.12 -m venv .venv || python -m venv .venv
  call .venv\Scripts\activate.bat
  pip install -r requirements.txt
) else (
  call .venv\Scripts\activate.bat
)
REM Environnement existant : installe les nouvelles dependances (ex. tzdata) si elles manquent.
python -c "import tzdata" 2>nul || pip install -r requirements.txt
if not exist config.yaml copy config.example.yaml config.yaml
python run_bot.py %*
pause
