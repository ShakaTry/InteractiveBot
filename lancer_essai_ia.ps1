# Essais pilotes IA : 42 derniers jours, heures 7 h-17 h UTC, seuil de confiance 0,50.
# Deux essais : trades calculés sur 1 000 EUR puis sur 5 000 EUR, plafond 10 $ chacun.
# Aucune connexion IBKR, aucun ordre : rejoue l'historique téléchargé.
# La clé Anthropic doit être dans la variable d'environnement ANTHROPIC_API_KEY (jamais dans un fichier).
Set-Location $PSScriptRoot
if (-not $env:ANTHROPIC_API_KEY) { $env:ANTHROPIC_API_KEY = [Environment]::GetEnvironmentVariable('ANTHROPIC_API_KEY','User') }
if (-not $env:ANTHROPIC_API_KEY) { Write-Host "Variable ANTHROPIC_API_KEY absente."; exit 1 }
$py = "..\InteractiveBot\.venv\Scripts\python.exe"
New-Item -ItemType Directory -Force results | Out-Null
& $py -B -X utf8 backtest.py --csv data/history/EURUSD.csv --ai --max-cost 10 --model claude-opus-5-5 --days 42 --db results/ia_1000_42j.sqlite *>&1 | Tee-Object results/ia_1000_42j.out.txt | Select-Object -Last 8
& $py -B -X utf8 backtest.py --config config_5000.yaml --start-equity 5000 --csv data/history/EURUSD.csv --ai --max-cost 10 --model claude-opus-5-5 --days 42 --db results/ia_5000_42j.sqlite *>&1 | Tee-Object results/ia_5000_42j.out.txt | Select-Object -Last 8
