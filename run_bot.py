"""Point d'entrée.  Exemples :
    python run_bot.py                      # lance avec config.yaml
    python run_bot.py --cycles 200         # nombre de tours limité
    python run_bot.py --report             # résumé du journal et des trades clôturés
    python run_bot.py --reactiver-perte-globale   # feu vert manuel après la perte globale max (bot arrêté)
    python run_bot.py --declarer-flux -200        # retrait de 200 EUR (positif : dépôt), bot arrêté
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from bot.config import load_config
from bot.journal import Journal


def setup_logging(path: str):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(path, encoding="utf-8")],
    )


def report_closed_trades(db, mode):
    print(f"=== Trades clôturés ({mode}) ===")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='closed_trades'").fetchone():
        print("Aucun historique des clôtures dans ce journal.")
        return
    total, assessed, wins, avg_win, avg_loss, estimated = db.execute(
        """SELECT COUNT(*), COUNT(pnl_eur), COUNT(CASE WHEN pnl_eur > 0 THEN 1 END),
                  AVG(CASE WHEN pnl_eur > 0 THEN pnl_eur END),
                  AVG(CASE WHEN pnl_eur < 0 THEN pnl_eur END),
                  COUNT(CASE WHEN valuation = 'conversion estimée' THEN 1 END)
           FROM closed_trades WHERE mode=?""",
        (mode,),
    ).fetchone()
    print(f"Trades : {total} ({total - assessed} sans résultat net, {estimated} avec conversion estimée)")
    rate = f"{100 * wins / assessed:.1f} % ({wins}/{assessed})" if assessed else "indisponible"
    print(f"Taux de réussite : {rate}")
    for label, amount in (("Gain moyen", avg_win), ("Perte moyenne", avg_loss)):
        value = f"{amount:+.2f} EUR" if amount is not None else "indisponible"
        print(f"{label} : {value}")
    if mode == "paper" and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_reconciliation_alerts'"
    ).fetchone():
        for symbol, detail, count in db.execute(
            """SELECT symbol, detail, COUNT(*) FROM paper_reconciliation_alerts
               GROUP BY symbol, detail ORDER BY symbol, detail"""
        ):
            print(f"Rapprochement à vérifier ({symbol}, {count}) : {detail}")


def report(db_path: str, mode: str):
    path = Path(db_path).resolve()
    if not path.is_file():
        print("Journal introuvable.")
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        print("=== Décisions de l'IA ===")
        for action, count in db.execute("SELECT action, COUNT(*) FROM decisions GROUP BY action"):
            print(f"  {action:6} {count}")
        print("=== Ordres envoyés ===", db.execute("SELECT COUNT(*) FROM orders").fetchone()[0])
        print("=== Coûts IA ===")
        for date, count, cost in db.execute(
            "SELECT substr(ts,1,10), COUNT(*), ROUND(SUM(cost_usd),4) FROM api_costs GROUP BY 1 ORDER BY 1 DESC LIMIT 10"
        ):
            print(f"  {date} : {count} appels, {cost} $")
        eq = db.execute("SELECT equity_eur FROM equity ORDER BY ts").fetchall()
        if eq:
            print(f"=== Capital === début {eq[0][0]:.2f} EUR, fin {eq[-1][0]:.2f} EUR")
        report_closed_trades(db, mode)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--cycles", type=int, default=None)
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--ai-in-sim", action="store_true", help="en mode sim, appeler quand même Claude (payant)")
    ap.add_argument("--reactiver-perte-globale", action="store_true",
                    help="feu vert manuel après la perte globale max (bot arrêté) ; repart du capital actuel")
    ap.add_argument("--declarer-flux", type=float, metavar="MONTANT",
                    help="déclare un dépôt (>0) ou un retrait (<0) en EUR, bot arrêté")
    args = ap.parse_args()

    cfg = load_config(args.config)
    if args.report:
        report(cfg.journal.sqlite_path, cfg.mode)
        return
    if args.reactiver_perte_globale:
        from bot.engine import reactivate_global_halt

        print(reactivate_global_halt(Path(cfg.journal.sqlite_path).parent / "risk_state.json"))
        return
    if args.declarer_flux is not None:
        from bot.engine import declare_flow

        journal = Journal(cfg.journal.sqlite_path)
        print(declare_flow(Path(cfg.journal.sqlite_path).parent / "risk_state.json", args.declarer_flux, journal))
        return
    setup_logging(cfg.journal.log_file)
    journal = Journal(cfg.journal.sqlite_path)

    from bot.decision import ClaudeDecider, RandomDecider
    from bot.engine import Engine

    if cfg.mode == "sim":
        from bot.broker import SimBroker

        broker = SimBroker(cfg, journal=journal)
        decider = ClaudeDecider(cfg.ai) if args.ai_in_sim else RandomDecider()
        engine = Engine(cfg, broker, decider, journal, clock=lambda: broker.now)
    else:
        from bot.broker import IbkrBroker

        broker = IbkrBroker(cfg, cfg.dry_run, journal=journal)
        # Verrous, capital de référence, compteur et heures d'entrée survivent au redémarrage.
        state = Path(cfg.journal.sqlite_path).parent / "risk_state.json"
        engine = Engine(cfg, broker, ClaudeDecider(cfg.ai), journal, state_path=state)

    logging.info("Démarrage : mode=%s dry_run=%s symboles=%s modèle=%s", cfg.mode, cfg.dry_run, cfg.market.symbols, cfg.ai.model)
    logging.info("Kill switch : créez le fichier %s pour tout fermer et arrêter.", cfg.risk.kill_switch_file)
    try:
        asyncio.run(engine.run(max_cycles=args.cycles))
    except KeyboardInterrupt:
        logging.info("Arrêt demandé (Ctrl+C). Les ordres stop/objectif déjà placés restent actifs chez IBKR.")
    if cfg.mode == "sim":
        print(f"Trades simulés : {len(broker.trades)}, PnL total {sum(t['pnl'] for t in broker.trades):.2f} EUR")


if __name__ == "__main__":
    main()
