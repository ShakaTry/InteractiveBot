# Essai pilote IA : 42 derniers jours, heures 7 h-17 h UTC, seuil de confiance 0,50, plafond 10 $.
# Aucune connexion IBKR, aucun ordre : rejoue l'historique téléchargé.
# Avant de lancer : la clé Anthropic doit être disponible dans CETTE fenêtre PowerShell, par exemple :
#   $env:ANTHROPIC_API_KEY = Read-Host "Clé Anthropic" -AsSecureString | ConvertFrom-SecureString -AsPlainText
# (PowerShell 7) ou simplement :  $env:ANTHROPIC_API_KEY = "sk-ant-..."
Set-Location $PSScriptRoot
if (-not $env:ANTHROPIC_API_KEY) { Write-Host "Clé Anthropic absente dans cette fenêtre : voir l'en-tête du script."; exit 1 }
$py = "..\InteractiveBot\.venv\Scripts\python.exe"
New-Item -ItemType Directory -Force results | Out-Null
& $py -B -X utf8 backtest.py --csv data/history/EURUSD.csv --ai --max-cost 10 --model claude-opus-5-5 --days 42 --db results/ia_pilote_42j_b.sqlite *>&1 | Tee-Object results/ia_pilote_42j_b.out.txt | Select-Object -Last 12
Write-Host "Terminé. Dites « essai fini » à Claude."
