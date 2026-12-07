@echo off
REM KILL SWITCH : cree STOP.txt, le bot ferme toutes les positions et s'arrete au prochain tour.
cd /d "%~dp0"
echo stop > STOP.txt
echo Kill switch active. Supprimez STOP.txt avant de relancer le bot.
pause
