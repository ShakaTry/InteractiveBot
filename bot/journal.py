"""Journal SQLite : décisions, ordres, capital, coûts API."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .closed_trades import ClosedTrade, PaperFill, PaperOrder, reconcile_paper


class Journal:
    def __init__(self, path: str, *, clock=None):
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS decisions(ts TEXT, symbol TEXT, action TEXT, confidence REAL,
                sl_pips REAL, tp_pips REAL, reasoning TEXT, verdict TEXT, market TEXT);
            CREATE TABLE IF NOT EXISTS orders(ts TEXT, symbol TEXT, action TEXT, units INTEGER,
                entry REAL, sl REAL, tp REAL, risk_eur REAL, dry_run INTEGER);
            CREATE TABLE IF NOT EXISTS equity(ts TEXT, equity_eur REAL);
            CREATE TABLE IF NOT EXISTS api_costs(ts TEXT, model TEXT, input_tokens INTEGER,
                output_tokens INTEGER, cache_read INTEGER, cost_usd REAL);
            CREATE TABLE IF NOT EXISTS events(ts TEXT, kind TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS closed_trades(
                mode TEXT NOT NULL, account TEXT NOT NULL, trade_id TEXT NOT NULL, symbol TEXT NOT NULL,
                side TEXT NOT NULL, units REAL NOT NULL, entry_price REAL NOT NULL, entry_time TEXT NOT NULL,
                exit_price REAL NOT NULL, exit_time TEXT NOT NULL, reason TEXT NOT NULL,
                fee_eur REAL, pnl_eur REAL, valuation TEXT NOT NULL,
                PRIMARY KEY (mode, account, symbol, trade_id));
            CREATE TABLE IF NOT EXISTS paper_fills(
                account TEXT NOT NULL, symbol TEXT NOT NULL, exec_key TEXT NOT NULL, revision INTEGER NOT NULL,
                time TEXT NOT NULL, side TEXT NOT NULL, units TEXT NOT NULL, price TEXT NOT NULL,
                kind TEXT NOT NULL, fee TEXT, fee_currency TEXT,
                client_id INTEGER, order_id INTEGER, perm_id INTEGER, order_ref TEXT, cum_units TEXT,
                PRIMARY KEY (account, symbol, exec_key));
            CREATE TABLE IF NOT EXISTS paper_orders(
                account TEXT NOT NULL, symbol TEXT NOT NULL, client_id INTEGER NOT NULL,
                order_id INTEGER NOT NULL, parent_id INTEGER NOT NULL, order_ref TEXT NOT NULL,
                bracket_id TEXT, reason TEXT NOT NULL,
                PRIMARY KEY (account, symbol, client_id, order_id, order_ref));
            CREATE TABLE IF NOT EXISTS paper_reconciliation_alerts(
                account TEXT NOT NULL, symbol TEXT NOT NULL, alert_key TEXT NOT NULL, detail TEXT NOT NULL,
                PRIMARY KEY (account, symbol, alert_key));
            """
        )

        self._migrate_paper_identity()

    def _migrate_paper_identity(self):
        # Les bases du premier prototype contiennent des fills sans identité d'ordre.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(paper_fills)")}
            if "client_id" not in columns:
                for column, sql_type in (
                    ("client_id", "INTEGER"), ("order_id", "INTEGER"), ("perm_id", "INTEGER"),
                    ("order_ref", "TEXT"), ("cum_units", "TEXT"),
                ):
                    self.db.execute(f"ALTER TABLE paper_fills ADD COLUMN {column} {sql_type}")
                self.db.execute(
                    "CREATE TABLE paper_v1_archive AS SELECT * FROM closed_trades WHERE mode='paper'"
                )
                self.db.execute(
                    """INSERT OR IGNORE INTO paper_reconciliation_alerts
                       SELECT DISTINCT account, symbol, 'legacy', 'Anciennes exécutions sans identité d’ordre'
                       FROM (SELECT account, symbol FROM paper_fills UNION SELECT account, symbol FROM paper_v1_archive)"""
                )
                self.db.execute("DELETE FROM closed_trades WHERE mode='paper'")

    def now(self) -> str:
        return self.clock().isoformat(timespec="seconds")

    def decision(self, symbol, d, verdict, market):
        self.db.execute(
            "INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?,?)",
            (self.now(), symbol, d.action, d.confidence, d.stop_loss_pips, d.take_profit_pips, d.reasoning, verdict, json.dumps(market)),
        )
        self.db.commit()

    def order(self, symbol, plan, dry_run):
        self.db.execute(
            "INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?)",
            (self.now(), symbol, plan.action, plan.units, plan.entry_limit, plan.stop_loss, plan.take_profit, plan.risk_eur, int(dry_run)),
        )
        self.db.commit()

    def equity(self, value):
        self.db.execute("INSERT INTO equity VALUES(?,?)", (self.now(), value))
        self.db.commit()

    def cost(self, u):
        self.db.execute(
            "INSERT INTO api_costs VALUES(?,?,?,?,?,?)",
            (self.now(), u.model, u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cost_usd),
        )
        self.db.commit()

    def event(self, kind, detail=""):
        self.db.execute("INSERT INTO events VALUES(?,?,?)", (self.now(), kind, detail))
        self.db.commit()

    def closed_trade(self, trade: ClosedTrade):
        with self.db:
            self.db.execute(
                "INSERT INTO closed_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                trade,
            )

    def paper_executions(self, account: str, fills: list[PaperFill]):
        with self.db:
            self.db.executemany(
                """INSERT INTO paper_fills VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT (account, symbol, exec_key) DO UPDATE SET
                       revision=excluded.revision, time=excluded.time, side=excluded.side,
                       units=excluded.units, price=excluded.price, kind=excluded.kind,
                       client_id=CASE WHEN excluded.revision=paper_fills.revision AND excluded.order_ref IS NULL
                           THEN paper_fills.client_id ELSE excluded.client_id END,
                       order_id=CASE WHEN excluded.revision=paper_fills.revision AND excluded.order_ref IS NULL
                           THEN paper_fills.order_id ELSE excluded.order_id END,
                       order_ref=CASE WHEN excluded.revision=paper_fills.revision
                           THEN COALESCE(excluded.order_ref, paper_fills.order_ref) ELSE excluded.order_ref END,
                       perm_id=CASE WHEN excluded.revision=paper_fills.revision
                           THEN COALESCE(excluded.perm_id, paper_fills.perm_id) ELSE excluded.perm_id END,
                       cum_units=CASE WHEN excluded.revision=paper_fills.revision
                           THEN COALESCE(excluded.cum_units, paper_fills.cum_units) ELSE excluded.cum_units END,
                       fee=CASE WHEN excluded.revision=paper_fills.revision
                           THEN COALESCE(excluded.fee, paper_fills.fee) ELSE excluded.fee END,
                       fee_currency=CASE WHEN excluded.revision=paper_fills.revision
                           THEN COALESCE(excluded.fee_currency, paper_fills.fee_currency)
                           ELSE excluded.fee_currency END
                   WHERE excluded.revision >= paper_fills.revision""",
                [(account, *fill) for fill in fills],
            )
            for symbol in {fill.symbol for fill in fills}:
                self._refresh_paper_state(account, symbol)

    def _refresh_paper_state(self, account: str, symbol: str):
        result = self._paper_state(account, symbol)
        self.db.execute(
            "DELETE FROM closed_trades WHERE mode='paper' AND account=? AND symbol=?",
            (account, symbol),
        )
        self.db.executemany("INSERT INTO closed_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", result.closed)
        self.db.execute(
            """DELETE FROM paper_reconciliation_alerts WHERE account=? AND symbol=?
               AND alert_key NOT IN ('legacy', 'snapshot')""",
            (account, symbol),
        )
        self.db.executemany(
            "INSERT INTO paper_reconciliation_alerts VALUES (?,?,?,?)",
            [(account, symbol, key, detail) for key, detail in result.alerts.items()],
        )
        return result

    def register_paper_orders(self, account: str, symbol: str, orders: list[PaperOrder]):
        with self.db:
            self.db.executemany(
                "INSERT INTO paper_orders VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                [(account, symbol, *order) for order in orders],
            )

    def _paper_state(self, account: str, symbol: str):
        fills = self.db.execute(
            """SELECT symbol, exec_key, revision, time, side, units, price, kind, fee, fee_currency,
                      client_id, order_id, perm_id, order_ref, cum_units
               FROM paper_fills WHERE account=? AND symbol=?""",
            (account, symbol),
        )
        orders = self.db.execute(
            """SELECT client_id, order_id, parent_id, order_ref, bracket_id, reason
               FROM paper_orders WHERE account=? AND symbol=?""",
            (account, symbol),
        )
        return reconcile_paper(account, list(map(PaperFill._make, fills)), list(map(PaperOrder._make, orders)))

    def paper_bracket_for_close(self, account: str, symbol: str, signed_units: float) -> str | None:
        opened = self._paper_state(account, symbol).open_units
        if len(opened) == 1:
            bracket, size = next(iter(opened.items()))
            if size == Decimal(str(signed_units)):
                return bracket
        return None

    def paper_check_reconnection(self, account: str, positions: dict[str, Decimal]):
        with self.db:
            self.db.execute("DELETE FROM paper_reconciliation_alerts WHERE account=? AND alert_key='snapshot'", (account,))
            symbols = self.db.execute("SELECT DISTINCT symbol FROM paper_orders WHERE account=?", (account,)).fetchall()
            for (symbol,) in symbols:
                result = self._refresh_paper_state(account, symbol)
                expected = sum(result.open_units.values(), Decimal(0))
                if expected != positions.get(symbol, Decimal(0)):
                    self.db.execute(
                        "INSERT INTO paper_reconciliation_alerts VALUES (?,?,?,?)",
                        (account, symbol, "snapshot", "Écart après connexion entre les exécutions et la position IBKR"),
                    )

    def spent_usd(self, since_prefix: str) -> float:
        """Coût API cumulé depuis un préfixe de date ISO ('2026-12' = le mois, '2026-12-05' = le jour)."""
        row = self.db.execute("SELECT COALESCE(SUM(cost_usd),0) FROM api_costs WHERE ts LIKE ?", (since_prefix + "%",)).fetchone()
        return float(row[0])
