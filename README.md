# Bot de trading IA très court terme (prototype, compte PAPIER)

Une IA (Claude, via l'API Anthropic) analyse le marché toutes les quelques minutes et décide
ACHETER / VENDRE / ATTENDRE / FERMER. Le bot passe les ordres tout seul chez Interactive Brokers,
sous le contrôle d'un gestionnaire de risque qui a toujours le dernier mot.

> **Ce prototype ne peut pas trader en réel** : le mode `live` est bloqué dans le code, et la connexion
> est refusée si le compte IBKR n'est pas un compte papier (identifiant commençant par `DU`).

## À lire avant tout (honnêtement)

- **Aucune preuve qu'un LLM gagne en trading très court terme.** Sur quelques minutes, le prix est très
  proche du hasard, et les professionnels utilisent des algorithmes en microsecondes. Ce bot est une
  expérience : on mesure en papier pendant plusieurs semaines avant d'envisager le réel.
- **Les coûts mangent un petit compte.** Avec 1 000 EUR :
  - Frais IBKR forex : environ 2 $ minimum par ordre, soit ~4 $ l'aller-retour (à vérifier sur la grille IBKR).
    Avec un risque de 10 EUR par trade (1 %), les frais en représentent déjà près de 40 %.
  - Budget IA : 80 $/mois correspond à **~8 % du capital par mois**. Le bot doit gagner plus que ça juste
    pour être à zéro.
- La simulation fournie avec des décisions **aléatoires** perd de l'argent (frais + spread) : c'est normal,
  et c'est la barre que l'IA doit battre.

## Architecture

```
 IBKR (TWS / IB Gateway, compte papier)
        │  prix, bougies 1 min, compte
        ▼
 features.py  ── résumé compact (mouvements en pips, RSI, ATR, 30 dernières bougies)
        ▼
 decision.py  ── Claude renvoie un JSON garanti : action, confiance, stop, objectif, raison
        ▼
 risk.py      ── vérifie et CALCULE LA TAILLE (l'IA ne choisit jamais la taille)
        ▼
 broker.py    ── ordre « bracket » : entrée limite + stop-loss + take-profit, tous chez IBKR
        ▼
 journal.py   ── SQLite : décisions, ordres, capital, coût de chaque appel IA
```

### Garde-fous (tous réglables dans `config.yaml`)

| Garde-fou | Valeur par défaut |
|---|---|
| Perte max par trade | 1 % du capital (10 EUR) dans `config.example.yaml` (0,5 % si la ligne `risk_per_trade_pct` est absente), **frais aller-retour compris** (`round_trip_fee_eur`, 3,8 EUR par défaut, et `stop_slippage_pips` si renseigné), sans dépasser ce qui reste avant la perte du jour ni avant la perte globale ; si les frais seuls dépassent ce budget, l'ordre est refusé |
| Perte max par jour | 2 % (20 EUR) : tout est fermé, plus de trade jusqu'au lendemain |
| Perte globale max | 10 % depuis le plus haut historique du capital (`max_drawdown_pct`), calculée sur `sizing_capital_eur` + gains et pertes cumulés (dépôts et retraits exclus, voir plus bas) : tout est fermé, plus aucune ouverture jusqu'à la réactivation manuelle ci-dessous |
| Trades max par jour | 10 |
| Positions ouvertes max | 1 |
| Levier max | 5x (limite légale ESMA : 30x) |
| Confiance IA minimum | 0,65 |
| Stop obligatoire | entre 5 et 40 pips, objectif ≥ 1,2 x stop |
| Capital au point d'envoi | relu après la décision puis juste avant la transmission : l'ordre est réduit ou bloqué, et un seuil franchi pose son verrou et met à plat |
| Objectif net de frais | gain net à l'objectif ≥ 1,2 x perte nette au stop (`min_reward_risk`), frais aller-retour des deux côtés et glissement du stop compris ; sinon l'ordre est refusé, raison chiffrée (aussi en backtest) |
| Spread max | 1,5 pip |
| Durée max d'une position | 60 min |
| Budget IA | 80 $/mois et 4 $/jour, ensuite le bot n'appelle plus l'IA |
| Kill switch | fichier `STOP.txt` (ou double-clic sur `stop_bot.bat`) : vu en 5 s au plus, même au démarrage et sans connexion ; le bot ne s'arrête qu'une fois le compte constaté à plat sur un état IBKR frais, sinon il réessaie (5 s, 10 s… 60 s max) |
| Week-end, vendredi soir, rollover 17h New York (`rollover_ny`) | pas de trading, positions et entrées en attente fermées |

Les stops et objectifs sont posés **chez IBKR** au moment de l'entrée : même si le PC plante, ils restent actifs.

Autres protections :
- Verrou de perte journalière, mise à plat en attente, capital de référence, compteur et heure d'entrée des positions
  sont gardés dans `data/risk_state.json` (écrit avant chaque ordre, et avant toute tentative de mise à plat :
  une coupure pendant la fermeture laisse le verrou en place ; une panne du journal SQLite n'empêche ni cet
  enregistrement ni la fermeture). Une mise à plat non confirmée est retentée à chaque tour, avec ou sans
  `STOP.txt`, même si le journal ou la lecture du capital échouent. S'il ne peut pas être écrit, aucune
  nouvelle position n'est ouverte ; les fermetures restent permises.
- Une position est datée par la première exécution de l'entrée de son bracket (référence `IB3:<id>:E`, même
  client et même ordre). L'heure enregistrée n'est reprise que pour ce même bracket. Sans heure fiable, ou si les
  stops actifs ne couvrent pas exactement la position, elle est fermée. Tant qu'IBKR n'a pas confirmé la quantité
  restante d'un stop, la protection est « inconnue » : le bot n'ouvre rien et ne présume aucune couverture.
- Une fermeture annule d'abord les ordres du bot, attend la confirmation d'IBKR, relit la position, puis seulement
  envoie la sortie au marché, après avoir revérifié qu'aucune sortie n'est déjà active et que la liaison tient.
- Après une coupure (TWS, Gateway ou liaison avec IBKR), aucune ouverture tant que positions et ordres ne sont pas resynchronisés
  sans nouvelle coupure pendant la relecture.
- Un ordre saisi à la main dans TWS ne peut pas être annulé par le bot (client API différent) : tant qu'il reste actif,
  le kill switch ne se termine pas (il le signale et réessaie). Annulez-le à la main dans TWS.
- Un `STOP.txt` créé pendant la préparation d'un ordre bloque son envoi (dernier contrôle juste avant la transmission
  à IBKR), et le bot le traite sans attendre le tour suivant.

### Réactivation après la perte globale max

Le verrou ne se lève ni au changement de jour ni au redémarrage. Après avoir analysé la perte :
1. arrêtez le bot (fermez sa fenêtre) ;
2. lancez `.\.venv\Scripts\python.exe run_bot.py --reactiver-perte-globale` ;
3. relancez le bot. Le capital actuel devient le nouveau plus haut de référence.

La réactivation ne lève que ce verrou : un arrêt sur perte du jour reste actif jusqu'au lendemain, et une mise à
plat non constatée reste à terminer. Les trois verrous sont distincts : perte du jour (jusqu'au lendemain), perte
globale (jusqu'à la réactivation) et `STOP.txt` (tant que le fichier existe). Si les seuils du jour et global sont
franchis ensemble, les deux verrous sont posés.

Un `data/risk_state.json` écrit par une version précédente, sans suivi de la perte globale, verrouille le bot au
premier démarrage : la baisse passée n'est pas connue. Vérifiez le compte, puis réactivez comme ci-dessus.

Dépôts et retraits : le bot ne les devine jamais. Toute variation du capital compte comme un résultat. Pour chaque
mouvement : arrêtez le bot, faites le dépôt ou le retrait, lancez
`.\.venv\Scripts\python.exe run_bot.py --declarer-flux <montant>` (négatif pour un retrait), puis relancez. Le montant
sort du capital suivi (perte du jour et globale) et la déclaration est journalisée (`account_flow`). Aucun verrou n'est
levé ; déclaré un jour où le bot a déjà relevé le capital, il met à plat et ne trade plus avant le lendemain.
Attention : un retrait oublié provoque au pire un faux arrêt, mais un **dépôt non déclaré compte comme un gain et peut
masquer une perte**. Déclarez toujours avant de relancer.

En compte papier, le résumé de compte [fourni par IBKR](https://interactivebrokers.github.io/tws-api/account_summary.html)
est actualisé environ toutes les trois minutes, ce qui empêche de valider la limite de perte globale de −10 % en temps réel.

### Frais et objectif net : exemple chiffré avec 1 000 EUR

Avec `risk_per_trade_pct: 1.0`, 3,8 EUR de frais et un stop de 20 pips sur EUR/USD :
- budget du trade : 10 EUR, dont 3,8 EUR de frais, donc 6,2 EUR de risque de marché, soit environ 3 350 unités ;
- stop touché : -6,2 EUR - 3,8 EUR = **-10 EUR** ;
- objectif à 30 pips (1,5 x le stop) : +9,30 EUR brut, **+5,50 EUR net**, moins que 1,2 x 10 EUR : trade refusé ;
- objectif à 51 pips (2,55 x le stop) : +15,80 EUR brut, +12 EUR net : trade accepté.

L'objectif doit donc valoir au moins **2,55 fois le stop** en début de journée, un peu plus après une perte (2,6 après
-10 EUR). Après un premier stop (-10 EUR), le budget du suivant est de 1 % de 990 EUR, soit 9,90 EUR : deux stops de suite
sans glissement coûtent au plus 19,90 EUR et n'atteignent pas forcément la perte journalière max (2 %, 20 EUR) ;
avec du glissement au stop, ils peuvent l'atteindre. Avec 0,5 % de risque, il
fallait environ 8 fois le stop.

### Mise à jour d'un environnement existant

Le paquet `tzdata` (fuseau de New York sous Windows) est nouveau. `start_bot.bat` l'installe s'il manque ;
sinon : `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`. Sans lui, le bot refuse de trader.
Dans un `config.yaml` existant sans ligne `rollover_ny`, `no_trade_utc: ["21:45-22:15"]` est ignoré
automatiquement ; les autres plages UTC sont conservées.

### Coût de l'IA

Un appel coûte environ **0,01 $** avec Claude Opus 5.5 en effort `low` (≈1 500 tokens envoyés, ≈300 reçus).

| Fréquence (1 symbole, 24h/5j) | Appels/mois | Coût estimé |
|---|---|---|
| toutes les 5 min (défaut) | ~6 300 | ~65-80 $ |
| toutes les minutes | ~31 000 | ~350 $ |

Le coût réel de chaque appel est enregistré : `python run_bot.py --report`.

## Installation sur Windows

1. **Python 3.12** : https://www.python.org/downloads/ (cochez « Add Python to PATH »).
2. **Clé Anthropic** : dans un terminal, `ant auth login` (connexion par navigateur à la Console Anthropic),
   ou créez une clé sur https://console.anthropic.com et définissez la variable d'environnement
   `ANTHROPIC_API_KEY`. Si vous utilisez Claude Code et qu'il signale que sa connexion `/login` expire,
   refaites `/login` d'abord, sinon il peut basculer sur cette connexion Console et la facturer.
3. **TWS ou IB Gateway** en mode **Paper Trading** (connexion avec vos identifiants papier).
   Dans TWS : *Fichier > Configuration globale > API > Paramètres* :
   - cochez « Enable ActiveX and Socket Clients »
   - décochez « Read-Only API »
   - port **7497** (TWS papier) ou **4002** (Gateway papier)
   - « Trusted IPs » : 127.0.0.1
4. Copiez ce dossier sur le PC, puis double-cliquez **`start_bot.bat`** (il installe tout au premier lancement
   et crée `config.yaml`).

## Les 3 étapes de test

1. **Simulation** (`mode: sim`) : marché aléatoire, décisions aléatoires, aucun coût. Vérifie que tout tourne.
   `start_bot.bat --cycles 300`
2. **Papier sans ordres** (`mode: paper`, `dry_run: true`) : vraies données IBKR, vraie IA, aucun ordre envoyé.
   On lit les décisions et leurs raisons dans `data/bot.log`.
3. **Papier complet** (`mode: paper`, `dry_run: false`) : le bot trade seul sur le compte papier.
   Minimum conseillé : 4 semaines et 100 trades avant de juger.

### Backtest (rejouer le passé avant le papier)

Avec TWS papier ouvert, téléchargez l'historique puis rejouez-le à travers le même moteur et les mêmes garde-fous :

```
python download_history.py --symbol EURUSD --days 20
python backtest.py --csv data/history/EURUSD.csv                    # décisions aléatoires : la barre à battre (gratuit)
python backtest.py --csv data/history/EURUSD.csv --ai --max-cost 5 --db data/essai-ia.sqlite
```

Choisissez un nouveau nom de fichier avec `--db` pour chaque essai afin de conserver les résultats précédents.

Le CSV est supposé horodater le début de chaque minute. Sans fuseau indiqué, ses heures sont lues en UTC.
Le backtest écarte les minutes qui n'étaient pas
clôturées à l'heure d'acquisition, choisie dans cet ordre :
1. `--acquired-at 2026-12-01T17:04:15Z` (fuseau obligatoire) ;
2. sinon le fichier de provenance voisin `EURUSD.csv.meta.json`, s'il est valide et que son empreinte
   correspond aux octets du CSV :
   `{"format": "interactivebot.csv-provenance/1", "acquired_at": "2026-12-01T17:04:15Z", "source": "IBKR MIDPOINT 1 min", "symbol": "EURUSD", "sha256": "<SHA-256 du CSV>"}`
   (`bot.replay.write_provenance` l'écrit ; un CSV modifié après coup invalide l'empreinte) ;
   Limite : la provenance **déclare** une heure, elle ne la prouve pas. L'empreinte garantit seulement les
   octets du CSV : modifier `acquired_at` dans le JSON change la borne sans être détecté. Ces fichiers sont
   locaux et produits par nos propres outils ; aucune heure de confiance (signature, horodatage externe)
   n'est mise en place ;
3. sinon, la dernière minute (la plus récente, après tri chronologique du fichier) est écartée (« heure d'acquisition non déclarée »), et avec elle
   le dernier agrégat qu'elle aurait complété. La date de modification du fichier n'est jamais utilisée.

Les agrégats incomplets sont signalés et ne
produisent aucun signal. Les extrêmes de leurs minutes clôturées restent disponibles pour exécuter les
sorties. L'heure de sortie simulée reste la clôture nominale de l'agrégat, qui peut dépasser la borne d'acquisition.

Dans le journal SQLite, `decisions.verdict` correspond au contrôle préalable. Une entrée peut encore être
bloquée juste avant l'envoi. Dans ce cas, le motif figure dans l'événement `order_blocked` et aucune ligne
d'ordre n'est ajoutée à `orders`.

Hypothèses prudentes : spread fixe de 0,6 pip, 3,8 EUR de frais par aller-retour (les mêmes pour la taille, le
filtre net et le résultat ; le simulateur `mode: sim` utilise aussi `round_trip_fee_eur`), si une bougie touche le stop
et l'objectif, le stop compte en premier, et une bougie qui ouvre au-delà du stop l'exécute à l'ouverture, côté bid
ou ask, plus `stop_slippage_pips`. Une journée de 24 h à 1 décision / 5 min coûte environ 3 $ d'IA.

Résumé à tout moment : `python run_bot.py --report`. Tests : `python -m pytest -q tests`.

### Contrôle de régression hors ligne

Depuis le dossier du projet sous Windows, exécutez la commande suivante.

```powershell
.\.venv\Scripts\python.exe -B check_regression.py
```

Le contrôle lance les tests puis rejoue 600 bougies EUR/USD synthétiques avec une graine fixe.
Il compare les décisions, ordres, positions clôturées, capital, événements et coûts du scénario à
`tests/fixtures/replay_v1.json`. Un second scénario, avec 0,5 EUR de frais et des ouvertures en gap au-delà du stop,
doit déclencher l'arrêt sur perte journalière (`tests/fixtures/replay_arret_journalier.json`).
Une différence, un arrêt non déclenché ou un test en échec donne un code de sortie non nul.
Les durées `tests_s` et `backtest_s` sont exprimées en secondes. Les données de cet essai sont temporaires.

## Fichiers

- `backtest.py`, `download_history.py`, `bot/replay.py` : backtest sur historique IBKR
- `run_bot.py` : point d'entrée · `start_bot.bat` / `stop_bot.bat` : lancement et kill switch
- `config.example.yaml` : tous les réglages commentés
- `bot/` : `engine.py` (boucle), `decision.py` (Claude), `risk.py`, `broker.py` (IBKR + simulateur),
  `features.py`, `journal.py`
- `tests/` : tests du gestionnaire de risque, du kill switch et d'une simulation complète

## Prochaines étapes possibles

- Interface Windows (fenêtre avec graphique, positions, bouton STOP), puis application installable.
- Décideur OpenAI en plus de Claude (l'interface `Decider` est prévue pour) pour comparer.
