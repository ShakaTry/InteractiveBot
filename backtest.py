"""Backtest : rejoue un historique à travers le même moteur, gestionnaire de risque compris.

    python backtest.py --csv data/history/EURUSD.csv                 # décisions aléatoires (gratuit)
    python backtest.py --csv data/history/EURUSD.csv --breakout      # cassure de 20 bougies (gratuit)
    python backtest.py --csv data/history/EURUSD.csv --ai --max-cost 5   # vraie IA, plafond 5 $
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

from bot.config import load_config
from bot.decision import BreakoutDecider, ClaudeDecider, RandomDecider, hold
from bot.engine import Engine
from bot.journal import Journal
from bot.replay import (ReplayBroker, chronological, closed_minutes, dedupe_minutes, parse_csv, provenance_path,
                        utc_times,
                        read_provenance, resample)


def print_target_gain(now, symbol, action, plan, verdict, *, fee_eur):
    if symbol != "EURUSD":
        return
    label = f"{now.isoformat()} EUR/USD {action} | Si l'objectif est atteint"
    if plan is None:
        print(f"{label} | montant indéterminé ({verdict})")
        return
    units = plan.units if action == "BUY" else -plan.units
    # À l'objectif EUR/USD, un euro vaut take_profit dollars.
    gross = units * (plan.take_profit - plan.entry_limit) / plan.take_profit
    print(f"{label} | {plan.units} unités, entrée {plan.entry_limit:.5f}, objectif {plan.take_profit:.5f}"
          f" | brut {gross:+.2f} EUR | frais aller-retour {fee_eur:.2f} EUR | net {gross - fee_eur:+.2f} EUR")


INPUT_MARGIN_TOKENS = 2000  # consignes de format JSON et enveloppe du message ajoutées par l'API (estimation)


def input_token_estimate(market: dict, position: dict) -> int:
    """ESTIMATION majorée des jetons d'entrée d'un appel : 1 jeton par octet (un jeton couvre au moins
    un octet) du prompt système, du schéma et de la charge réelle, plus une marge fixe. Vérifiée après
    chaque appel par ReplayDecider (coût réel <= borne), qui coupe l'IA si elle était dépassée."""
    from bot.decision import DECISION_SCHEMA, SYSTEM_PROMPT

    payload = json.dumps({"market": market, "position": position}, separators=(",", ":"))
    return (len(SYSTEM_PROMPT.encode()) + len(json.dumps(DECISION_SCHEMA).encode())
            + len(payload.encode()) + INPUT_MARGIN_TOKENS)


def claude_call_bound(ai):
    """Borne ($) du coût d'un appel Claude, calculée AVANT l'appel, avec la même formule que le journal
    (ClaudeDecider._cost). Partie GARANTIE : sortie = max_tokens (réflexion comprise, plafonnée par l'API)
    au prix de sortie, et chaque jeton d'entrée facturé au tarif d'entrée le plus élevé
    (normal, écriture de cache x1,25, lecture de cache). Partie ESTIMÉE : le nombre de jetons d'entrée
    (input_token_estimate). Prix non finis ou négatifs, ou max_tokens < 1 : ValueError."""
    prices = {"price_input_per_mtok": ai.price_input_per_mtok, "price_output_per_mtok": ai.price_output_per_mtok,
              "price_cache_read_per_mtok": ai.price_cache_read_per_mtok}
    for name, v in prices.items():
        if not (isinstance(v, (int, float)) and math.isfinite(v) and v >= 0):
            raise ValueError(f"prix IA invalide : {name}={v!r} (fini et >= 0 attendu)")
    if not (isinstance(ai.max_tokens, int) and ai.max_tokens >= 1):
        raise ValueError(f"max_tokens invalide : {ai.max_tokens!r}")
    in_rate = max(ai.price_input_per_mtok, ai.price_input_per_mtok * 1.25, ai.price_cache_read_per_mtok)
    out_cost = ai.max_tokens * ai.price_output_per_mtok

    def bound(market: dict, position: dict) -> float:
        return (input_token_estimate(market, position) * in_rate + out_cost) / 1_000_000

    return bound


class ReplayDecider:
    """Enveloppe du décideur pendant un backtest (interface stable) :
    - `inner` : le décideur enveloppé ; les autres attributs lui sont délégués ; bot.decision.unwrap_decider()
      le retrouve pour les tests de type (isinstance) ;
    - bougie incomplète en dernière position : aucun signal (HOLD), le décideur n'est pas appelé ;
    - décideur payant (`call_bound` fourni) : appelé seulement si dépensé + borne(appel) <= plafond ;
      un coût réel au-dessus de sa borne coupe l'IA pour la suite. Décideur gratuit (`call_bound=None` :
      aléatoire, cassure...) : jamais bloqué par le plafond.
    Le moteur appelle decide() dans un fil de travail (asyncio.to_thread) : aucune lecture SQLite ici. La
    dépense déjà engagée est lue une fois dans le fil propriétaire (constructeur), puis tenue en mémoire
    à partir des coûts renvoyés par chaque appel (les mêmes que le moteur inscrit au journal)."""

    def __init__(self, inner, broker, journal, max_cost: float, call_bound=None):
        self.inner, self.broker = inner, broker
        self.max_cost, self.call_bound = max_cost, call_bound
        self.spent = journal.spent_usd("") if journal is not None else 0.0
        self.tripped = ""

    def __getattr__(self, name):
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)

    def decide(self, market: dict, position: dict):
        if self.broker.last_bar_partial():
            return hold("bougie incomplète : pas de signal"), None
        if self.call_bound is None:
            return self.inner.decide(market, position)
        if self.tripped:
            return hold(self.tripped), None
        if self.max_cost <= 0:  # plafond nul : aucun appel payant, même à prix configuré nul
            return hold(f"plafond IA du backtest : {self.max_cost:.2f} $"), None
        bound = self.call_bound(market, position)
        if not (math.isfinite(bound) and self.spent + bound <= self.max_cost):
            return hold(f"plafond IA du backtest : {self.spent:.4f} $ + {bound:.4f} $ > {self.max_cost:.2f} $"), None
        decision, usage = self.inner.decide(market, position)
        cost = usage.cost_usd if usage else 0.0
        self.spent += cost
        if cost > bound:
            self.tripped = f"IA coupée : borne dépassée ({cost:.4f} $ > {bound:.4f} $)"
        return decision, usage


def last_days(bars, days: float, bar_minutes: int, warmup: int = 120):
    """Fenêtre des `days` derniers jours calendaires. Retourne (bougies, indice de la 1re bougie de la fenêtre) :
    les `warmup` bougies d'avant servent d'historique seulement, aucune décision n'y est prise."""
    end = datetime.fromisoformat(bars[-1].time) + timedelta(minutes=bar_minutes)
    start = end - timedelta(days=days)
    first = next((i for i, b in enumerate(bars) if datetime.fromisoformat(b.time) >= start), len(bars))  # len : aucune
    kept = bars[max(0, first - warmup):]
    return kept, first - max(0, first - warmup)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--start-equity", type=float, default=1000.0, help="capital de départ simulé en EUR")
    ap.add_argument("--csv", required=True)
    ap.add_argument("--acquired-at", metavar="ISO8601",
                    help="heure d'acquisition du CSV avec fuseau (défaut : fichier <csv>.meta.json si son empreinte "
                         "correspond, sinon la dernière minute du CSV est écartée)")
    deciders = ap.add_mutually_exclusive_group()
    deciders.add_argument("--ai", action="store_true", help="utiliser Claude (payant)")
    deciders.add_argument("--breakout", action="store_true", help="utiliser la cassure de 20 bougies (gratuit)")
    ap.add_argument("--max-cost", type=float, default=5.0, help="plafond de dépense IA en $ pour ce backtest")
    ap.add_argument("--spread", type=float, default=0.6, help="spread supposé en pips")
    ap.add_argument("--fee", type=float, default=3.8, help="frais aller-retour supposés en EUR")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--rand-rr", type=float, default=1.5, help="référence aléatoire : objectif / stop (2.6 avec le filtre net)")
    ap.add_argument("--rand-close", type=float, default=0.1, help="référence aléatoire : probabilité de fermer à chaque décision")
    ap.add_argument("--model", help="modèle Claude, ex. claude-opus-5-5 ou claude-haiku-5-5")
    ap.add_argument("--days", type=float, default=None, help="ne rejouer que les N derniers jours du fichier")
    ap.add_argument("--db", default="data/backtest.sqlite")
    ap.add_argument("--bar-minutes", type=int, default=None, help="taille des bougies (défaut : celle de config.yaml)")
    args = ap.parse_args()
    if not (math.isfinite(args.max_cost) and args.max_cost >= 0):
        ap.error("--max-cost doit être un nombre fini et positif ou nul")

    cfg = load_config(args.config)
    cfg.mode, cfg.dry_run = "sim", False
    cfg.risk.round_trip_fee_eur = args.fee  # mêmes frais pour le dimensionnement et pour le résultat
    cfg.ai.monthly_budget_usd = cfg.ai.daily_budget_usd = args.max_cost  # plafond global du backtest
    PRICES = {"claude-opus-5-5": (4.0, 20.0, 0.20), "claude-haiku-5-5": (0.10, 0.50, 0.01),
              "claude-sonnet-5-5": (2.0, 10.0, 0.10)}
    if args.model:
        cfg.ai.model = args.model
        if args.model in PRICES:
            cfg.ai.price_input_per_mtok, cfg.ai.price_output_per_mtok, cfg.ai.price_cache_read_per_mtok = PRICES[args.model]
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    bm = args.bar_minutes if args.bar_minutes is not None else int(cfg.market.bar_size.split()[0])
    if bm < 1:
        ap.error("la durée des bougies doit être positive")
    cfg.market.bar_size = f"{bm} min" if bm == 1 else f"{bm} mins"
    csv_path = Path(args.csv)
    csv_bytes = csv_path.read_bytes()  # mêmes octets pour l'empreinte et pour les bougies
    now = datetime.now(timezone.utc)
    # Borne d'acquisition : --acquired-at, sinon provenance déclarée (empreinte vérifiée), sinon aucune.
    # La date de modification du fichier n'est jamais utilisée : elle ne prouve pas la clôture.
    acquired_at, rejected = read_provenance(csv_path, csv_bytes, cfg.market.symbols[0], now)
    if rejected:
        print(f"ATTENTION : provenance ignorée ({provenance_path(csv_path).name}) : {rejected}")
    if args.acquired_at is None:
        if acquired_at is not None:
            print(f"Heure d'acquisition déclarée par {provenance_path(csv_path).name} : {acquired_at.isoformat()}")
    else:
        try:
            acquired_at = datetime.fromisoformat(args.acquired_at)
        except ValueError:
            ap.error("--acquired-at attend une date/heure ISO 8601 avec fuseau")
        if acquired_at.tzinfo is None:
            ap.error("--acquired-at attend une date/heure ISO 8601 avec fuseau")
        if acquired_at > now:
            ap.error("--acquired-at doit être antérieur ou égal à l'heure actuelle")
    ordered, moved = chronological(parse_csv(csv_bytes))
    if moved:
        print(f"ATTENTION : CSV hors ordre chronologique ({moved} ligne(s) déplacée(s)) : trié sur l'heure UTC")
    raw_minutes, dups = dedupe_minutes(ordered)
    raw_minutes = utc_times(raw_minutes)
    if dups:
        print(f"ATTENTION : {dups} ligne(s) en double dans le CSV (même minute), écartée(s) ; 1re occurrence gardée")
    if acquired_at is None:
        # Sans borne déclarée, la dernière minute a pu être relevée encore ouverte : on la retire, et avec
        # elle le dernier agrégat qu'elle aurait complété. Au pire une minute perdue, jamais un signal futur.
        minutes = raw_minutes[:-1]
        if raw_minutes:
            print("ATTENTION : dernière minute écartée : heure d'acquisition non déclarée "
                  "(--acquired-at ou fichier de provenance .meta.json)")
    else:
        minutes = closed_minutes(raw_minutes, acquired_at)
        if len(minutes) < len(raw_minutes):
            print(f"ATTENTION : {len(raw_minutes) - len(minutes)} minute(s) non clôturée(s) à l'acquisition, écartée(s)")
    bars = resample(minutes, bm)
    if not bars:
        ap.error("le CSV ne contient aucune minute clôturée à l'acquisition")
    first, trade_from = 0, None  # sans --days : préchauffage par défaut (120 bougies, dernière laissée au trading)
    if args.days:
        # Préchauffage disponible (<= 120 bougies) = historique seulement ; 1re décision à la clôture de la
        # 1re bougie de la fenêtre (le moteur exige lui-même 30 bougies) ; fenêtre vide : aucune décision.
        bars, first = last_days(bars, args.days, bm)
        trade_from = first
    broker = ReplayBroker(cfg, bars, spread_pips=args.spread, fee_eur=args.fee, bar_minutes=bm,
                          source_minutes=minutes, trade_from=trade_from,
                          start_equity=args.start_equity)
    if broker.partial_bars:
        print(f"ATTENTION : {len(broker.partial_bars)} bougie(s) de {bm} min incomplète(s) (minutes manquantes), "
              f"ex. {broker.partial_bars[0]}")
    starting_cash = broker.cash
    if args.ai:
        decider, decider_label = ClaudeDecider(cfg.ai), "Claude " + cfg.ai.model
    elif args.breakout:
        decider, decider_label = BreakoutDecider(), "cassure de 20 bougies"
    else:
        decider = RandomDecider(args.seed, reward_risk=args.rand_rr, close_prob=args.rand_close)
        decider_label = "aléatoire"
    db = Path(args.db)
    trades_path = db.with_suffix(".trades.json")
    if trades_path.exists() or trades_path == db:
        ap.error("fichier de résultats déjà utilisé ; choisissez un autre nom avec --db")
    db.parent.mkdir(parents=True, exist_ok=True)
    try:
        db.touch(exist_ok=False)
    except FileExistsError:
        ap.error("base déjà existante ; choisissez un autre nom avec --db")

    def replay_clock():
        return broker.now

    journal = Journal(str(db), clock=replay_clock)
    # Réutiliser le fichier de journal SQLite entre les validations sur disque.
    journal.db.execute("PRAGMA journal_mode=TRUNCATE").fetchone()
    decider = ReplayDecider(decider, broker, journal, args.max_cost,
                            call_bound=claude_call_bound(cfg.ai) if args.ai else None)
    engine = Engine(cfg, broker, decider, journal, clock=replay_clock, publish_status=False,
                    on_intent=partial(print_target_gain, fee_eur=broker.fee_eur))
    engine.ai_budget_ok = lambda: (True, "")  # plafond tenu par ReplayDecider, appel par appel
    asyncio.run(engine.run())

    t = broker.trades
    # Détail des trades (sortie : stop / objectif / fermeture) à côté de la base
    with trades_path.open("x", encoding="utf-8") as f:
        json.dump(t, f, ensure_ascii=False, indent=1)
    wins = [x for x in t if x["pnl"] > 0]
    pnl = broker.cash - starting_cash
    cost = journal.spent_usd("")
    print(f"\n=== Backtest {Path(args.csv).name} : {bars[min(first, len(bars) - 1)].time[:10]} -> {bars[-1].time[:10]} ===")
    if first >= len(bars):
        print("ATTENTION : aucune clôture de bougie dans la fenêtre --days : aucune décision")
    if decider.tripped:
        print(f"ATTENTION : {decider.tripped}")
    if broker.unobserved_while_open:
        print(f"Non observé     : {len(broker.unobserved_while_open)} intervalle(s) avec position ouverte, "
              f"ex. {broker.unobserved_while_open[0]}")
    print(f"Décideur        : {decider_label}")
    print(f"Trades          : {len(t)}  (gagnants {len(wins)}, {100 * len(wins) / max(1, len(t)):.0f} %)")
    print(f"PnL après frais : {pnl:+.2f} EUR  (frais inclus : {len(t) * args.fee:.2f} EUR)")
    print(f"Coût IA         : {cost:.2f} $")
    print(f"Résultat net    : {pnl - cost / 1.08:+.2f} EUR sur {starting_cash:g} EUR")
    print(f"Détail des décisions : {db}")


if __name__ == "__main__":
    main()
