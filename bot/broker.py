"""Accès au courtier : Interactive Brokers (ib_async) ou simulateur."""
from __future__ import annotations

import logging
import math
import random
from pathlib import Path
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from .closed_trades import ClosedTrade, PaperFill, PaperOrder, new_bracket_id, order_reference
from .features import Bar
from .fx import pip_size, split
from .risk import OrderPlan

log = logging.getLogger(__name__)


class PaperOnlyError(RuntimeError):
    pass


# États ib_async : ordre qui travaille encore / ordre terminé.
WORKING = frozenset({"PreSubmitted", "Submitted"})
DONE = frozenset({"Filled", "Cancelled", "ApiCancelled", "Inactive"})
ENTRY_EXIT_ROLES = frozenset({"E", "T", "S"})                     # ordres d'un bracket
MARKET_EXIT_ROLES = frozenset({"D", "F", "K", "UD", "UF", "UK"})  # sorties au marché
_IB3 = re.compile(r"^IB3:([A-Za-z0-9_-]{22}):(U?[DFK]|[ETS])$")


def parse_order_reference(ref) -> tuple[str, str] | None:
    """'IB3:<id>:<rôle>' (convention 003) -> (id, rôle) ; None pour toute autre référence."""
    m = _IB3.match(ref or "")
    return (m.group(1), m.group(2)) if m else None


def _remaining(trade) -> float | None:
    """Quantité non encore exécutée d'un ordre, None si elle n'est pas encore connue : entre le rappel
    openOrder d'ib_async (OrderStatus sans filled ni remaining) et le premier orderStatus."""
    status = trade.orderStatus
    remaining = getattr(status, "remaining", None)
    filled = getattr(status, "filled", None)
    if remaining is None or (not remaining and not filled):
        return None  # jamais présumer la quantité totale de l'ordre
    return float(remaining)


# --------------------------------------------------------------------------- IBKR
class IbkrBroker:
    """Interactive Brokers via TWS ou IB Gateway (API socket), bibliothèque ib_async."""

    def __init__(self, cfg, dry_run: bool, *, journal=None):
        from ib_async import IB

        self.cfg = cfg
        self.dry_run = dry_run
        self.ib = IB()
        self.account = ""
        self._contracts: dict = {}
        self._ticks: dict[str, float] = {}
        self.journal = journal
        self._recorded_fills = {}
        self._listening_for_fills = False
        self._listening_for_errors = False
        self.synced = False   # positions et ordres relus sans erreur depuis la dernière connexion
        self.link_ok = True   # liaison TWS/Gateway <-> serveurs IBKR (codes 1100/1101/1102/2110)
        self._link_losses = 0  # événements de perte de liaison ; une relecture n'est valable que sans perte pendant

    realtime = True       # attente réelle : le moteur découpe l'attente pour voir le kill switch
    CONNECT_TIMEOUT = 10
    CANCEL_WAIT_S = 5     # attente des accusés d'annulation avant une sortie au marché

    # ------------------------------------------------------------------ état de la connexion
    @property
    def ready(self) -> bool:
        """Socket ouverte, liaison IBKR bonne et positions/ordres synchronisés."""
        return self.ib.isConnected() and self.link_ok and self.synced

    async def ensure_connected(self):
        """ib_async ne se reconnecte pas seul : reconnexion de la socket, ou resynchronisation après 1101."""
        if not self.ib.isConnected():
            log.warning("Socket TWS/Gateway fermée, (re)connexion...")
            await self.connect()
        elif not self.synced and self.link_ok:
            await self._resync()

    async def _resync(self) -> bool:
        """Relit positions et ordres. Réussie seulement si aucune perte de liaison (1100/2110/1101) n'est
        survenue pendant la relecture : sinon les données relues peuvent déjà être périmées."""
        import asyncio

        losses = getattr(self, "_link_losses", 0)
        try:
            await asyncio.wait_for(
                asyncio.gather(self.ib.reqPositionsAsync(), self.ib.reqAllOpenOrdersAsync()), self.CONNECT_TIMEOUT
            )
        except Exception as e:
            log.error("Relecture positions/ordres impossible (%r) ; ouvertures bloquées", e)
            self.synced = False
            return False
        self.synced = getattr(self, "_link_losses", 0) == losses
        if not self.synced:
            log.warning("Perte de liaison pendant la relecture : nouvelle synchronisation nécessaire")
        return self.synced

    def _on_ib_error(self, req_id, code, message, contract=None):
        if code in (1100, 2110, 1101):
            self._link_losses = getattr(self, "_link_losses", 0) + 1
        if code in (1100, 2110):
            self.link_ok = False
            log.warning("Liaison TWS/Gateway <-> IBKR coupée (%s) : ouvertures bloquées", code)
        elif code == 1101:  # rétablie, données perdues
            self.link_ok, self.synced = True, False
            log.warning("Liaison IBKR rétablie avec perte de données (1101) : resynchronisation")
        elif code == 1102:  # rétablie, données conservées
            self.link_ok = True
            log.info("Liaison IBKR rétablie (1102)")

    def _unsubscribe_errors(self):
        if getattr(self, "_listening_for_errors", False):
            self.ib.errorEvent -= self._on_ib_error
            self._listening_for_errors = False

    # ------------------------------------------------------------------ identité des ordres (IB3)
    def _account_trades(self, con=None) -> list:
        """Ordres actifs de CE compte, éventuellement sur un contrat."""
        return [t for t in self.ib.openTrades()
                if t.order.account == self.account and (con is None or t.contract.conId == con.conId)]

    def _own(self, trade) -> bool:
        """Ordre passé par ce client API (seuls ceux-là sont annulables par lui)."""
        return trade.order.clientId == self.cfg.ibkr.client_id

    def _bot_role(self, trade) -> str | None:
        """Rôle IB3 d'un ordre du bot (E, T, S, D, F, K, UD, UF, UK), sinon None."""
        parsed = parse_order_reference(trade.order.orderRef) if self._own(trade) else None
        return parsed[1] if parsed else None

    def _bot_trades(self, con=None, roles=None) -> list:
        return [t for t in self._account_trades(con)
                if (r := self._bot_role(t)) is not None and (roles is None or r in roles)]

    async def pending_entries(self, symbol: str) -> int:
        """Entrées du bot encore actives (annulation non confirmée comprise) : la capacité reste réservée."""
        return len(self._bot_trades(await self._contract(symbol), {"E"}))

    async def cancel_entries(self, symbol: str) -> int:
        """Annule l'entrée seulement (pas ses enfants). Retourne le nombre de demandes envoyées."""
        if self.dry_run or not self.ready:
            return 0
        sent = 0
        for t in self._bot_trades(await self._contract(symbol), {"E"}):
            if t.orderStatus.status != "PendingCancel":
                self.ib.cancelOrder(t.order)
                sent += 1
        return sent

    async def protected_units(self, symbol: str, units: float) -> float | None:
        """Quantité réellement couverte par les stops actifs du bot (None si l'état n'est pas fiable).
        Un stop en cours d'annulation ne protège plus ; seul le reste non exécuté compte."""
        if not self.ready:
            return None
        side = "SELL" if units > 0 else "BUY"
        left = [_remaining(t) for t in self._bot_trades(await self._contract(symbol), {"S"})
                if t.order.action == side and t.orderStatus.status in WORKING]
        if any(q is None for q in left):
            return None  # un stop actif dont la quantité restante n'est pas encore établie : état inconnu
        return sum(left)

    async def entry_time(self, symbol: str, units: float):
        """(heure, bracket) de la PREMIÈRE exécution de l'entrée du bracket courant, identité vérifiée :
        le bracket est celui du stop actif du bot, l'exécution vient de ce client et de cet orderId.
        (None, bracket) si le bracket est identifié mais son exécution n'est plus renvoyée par IBKR ;
        None si le bracket courant ne peut pas être identifié."""
        con = await self._contract(symbol)
        side = "SELL" if units > 0 else "BUY"
        stops = [t for t in self._bot_trades(con, {"S"}) if t.order.action == side and t.orderStatus.status in WORKING]
        brackets = {(parse_order_reference(t.order.orderRef)[0], t.order.parentId) for t in stops}
        if len(brackets) != 1:
            return None  # aucun bracket, ou plusieurs : impossible de dater sans ambiguïté
        bracket_id, entry_order_id = brackets.pop()
        times = [f.execution.time for f in self.ib.fills()
                 if f.execution.acctNumber == self.account and f.contract.conId == con.conId
                 and f.execution.clientId == self.cfg.ibkr.client_id and f.execution.orderId == entry_order_id
                 and f.execution.orderRef == order_reference(bracket_id, "entrée")]
        return (min(times) if times else None), bracket_id

    async def is_flat(self) -> bool:
        """Constat sur un état FRAIS : aucune position forex et aucun ordre de ce client sur ce compte.
        Les ordres d'autres clients (TWS manuel) ne sont pas annulables par ce client : signalés seulement."""
        if not self.ready or not await self._resync():
            return False
        foreign = [t for t in self._account_trades() if not self._own(t)]
        if foreign:  # non annulables par ce client : le compte n'est pas à plat tant qu'ils restent actifs
            log.warning("%d ordre(s) d'autres clients API (TWS manuel...) encore actifs sur le compte : "
                        "annulez-les à la main ; mise à plat non constatée", len(foreign))
        return not any(p.position and p.contract.secType == "CASH" for p in self.ib.positions(self.account)) \
            and not self._account_trades()

    async def connect(self):
        self._unsubscribe_fills()
        self._unsubscribe_errors()
        self.synced = False
        self.link_ok = True
        losses = getattr(self, "_link_losses", 0)
        # Écoute AVANT connectAsync : un 1100 émis pendant la connexion n'est pas perdu.
        self.ib.errorEvent += self._on_ib_error
        self._listening_for_errors = True
        c = self.cfg.ibkr
        # raiseSyncErrors : une synchronisation expirée coupe la connexion et lève une erreur,
        # au lieu de laisser une connexion active avec des caches vides.
        await self.ib.connectAsync(c.host, c.port, clientId=c.client_id, timeout=self.CONNECT_TIMEOUT,
                                   raiseSyncErrors=True)
        accounts = self.ib.managedAccounts()
        if not accounts:
            raise RuntimeError("Aucun compte renvoyé par TWS/Gateway")
        self.account = accounts[0]
        # Garde-fou : les comptes papier IBKR commencent par "DU" (ou "DF" pour certains conseillers).
        if not self.account.startswith(("DU", "DF")):
            self.ib.disconnect()
            raise PaperOnlyError(
                f"Le compte connecté ({self.account}) n'est pas un compte PAPIER. "
                "Connectez TWS/Gateway en mode Paper Trading."
            )
        log.info("Connecté à IBKR, compte papier %s", self.account)
        # Un 1101 reçu pendant la connexion invalide la synchronisation initiale : relecture au prochain tour.
        self.synced = getattr(self, "_link_losses", 0) == losses
        if self.journal is not None:
            self._recorded_fills.clear()
            self.ib.execDetailsEvent += self._record_executions
            self.ib.commissionReportEvent += self._record_executions
            self._listening_for_fills = True
            self._record_executions()
            self._check_execution_coverage()

    def _check_execution_coverage(self):
        try:
            positions = {
                p.contract.symbol + p.contract.currency: Decimal(str(p.position))
                for p in self.ib.positions(self.account) if p.contract.secType == "CASH"
            }
            self.journal.paper_check_reconnection(self.account, positions)
        except Exception:
            log.exception("Impossible de vérifier la couverture des exécutions après connexion")

    def _record_executions(self, *_):
        if self.journal is None:
            return
        try:
            changed = {}
            for fill in self.ib.fills():
                ex = fill.execution
                if ex.acctNumber != self.account:
                    continue
                record = PaperFill.from_ibkr(fill)
                if record is not None and record != self._recorded_fills.get(ex.execId):
                    changed[ex.execId] = record
            if changed:
                self.journal.paper_executions(self.account, list(changed.values()))
                self._recorded_fills.update(changed)
        except Exception:
            log.exception("Exécutions papier non journalisées ; nouvel essai au prochain relevé")

    def _unsubscribe_fills(self):
        if self._listening_for_fills:
            self.ib.execDetailsEvent -= self._record_executions
            self.ib.commissionReportEvent -= self._record_executions
            self._listening_for_fills = False

    async def disconnect(self):
        if self.journal is not None:
            self._record_executions()
        self._unsubscribe_fills()
        self._unsubscribe_errors()
        self.ib.disconnect()

    async def _contract(self, symbol: str):
        if symbol not in self._contracts:
            from ib_async import Forex

            con = Forex(symbol)
            await self.ib.qualifyContractsAsync(con)
            details = await self.ib.reqContractDetailsAsync(con)
            self._contracts[symbol] = con
            self._ticks[symbol] = float(details[0].minTick) if details else pip_size(symbol) / 2
        return self._contracts[symbol]

    async def min_tick(self, symbol: str) -> float:
        await self._contract(symbol)
        return self._ticks[symbol]

    async def equity_eur(self) -> float:
        values = await self.ib.accountSummaryAsync(self.account)
        for v in values:
            if v.tag == "NetLiquidation" and v.currency == self.cfg.ibkr.account_currency:
                return float(v.value)
        for v in values:
            if v.tag == "NetLiquidation":
                return float(v.value)
        raise RuntimeError("NetLiquidation introuvable")

    async def quote(self, symbol: str) -> tuple[float, float]:
        con = await self._contract(symbol)
        [t] = await self.ib.reqTickersAsync(con)
        bid, ask = float(t.bid or "nan"), float(t.ask or "nan")
        if not (0 < bid <= ask and math.isfinite(ask)):
            raise RuntimeError(f"Pas de cotation pour {symbol} (marché fermé ?)")
        return bid, ask

    async def bars(self, symbol: str) -> list[Bar]:
        con = await self._contract(symbol)
        m = self.cfg.market
        size, unit = m.bar_size.split()
        unit_seconds = {"sec": 1, "min": 60, "hour": 3600}
        unit = unit.lower().rstrip("s")
        if unit not in unit_seconds:
            raise ValueError(f"Taille de bougie intrajournalière attendue : {m.bar_size}")
        duration = timedelta(seconds=int(size) * unit_seconds[unit])
        if duration <= timedelta(0):
            raise ValueError(f"Taille de bougie invalide : {m.bar_size}")
        # Le relevé peut traverser une clôture pendant l'appel réseau.
        as_of = datetime.now(timezone.utc)
        raw = await self.ib.reqHistoricalDataAsync(con, "", m.history, m.bar_size, "MIDPOINT", False, formatDate=2)
        closed = []
        for b in raw:
            opened = datetime.fromisoformat(str(b.date))
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=timezone.utc)
            if opened + duration <= as_of:
                closed.append(Bar(str(b.date), float(b.open), float(b.high), float(b.low), float(b.close)))
        return closed

    async def to_eur(self, ccy: str) -> float:
        """Combien vaut 1 unité de `ccy` en EUR."""
        if ccy == "EUR":
            return 1.0
        bid, ask = await self.quote(f"EUR{ccy}")
        return 1 / ((bid + ask) / 2)

    async def position(self, symbol: str) -> float:
        con = await self._contract(symbol)
        for p in self.ib.positions(self.account):
            if p.contract.conId == con.conId:
                return float(p.position)
        return 0.0

    async def open_positions(self) -> int:
        """Symboles occupés : position ouverte OU entrée du bot encore active (capacité réservée)."""
        busy = {p.contract.conId for p in self.ib.positions(self.account) if p.position and p.contract.secType == "CASH"}
        busy |= {t.contract.conId for t in self._bot_trades(roles={"E"})}
        return len(busy)

    async def place_bracket(self, symbol: str, plan: OrderPlan, *, precheck=None):
        con = await self._contract(symbol)
        if not self.ready:  # revérifié au moment même de l'envoi (un 1100 a pu arriver pendant le cycle)
            log.warning("Bracket %s non envoyé : connexion IBKR non prête", symbol)
            return False
        if self.dry_run:
            log.info("[DRY RUN] ordre non envoyé : %s", plan)
            return
        bracket = self.ib.bracketOrder(plan.action, plan.units, plan.entry_limit, plan.take_profit, plan.stop_loss)
        bracket_id = new_bracket_id()
        registrations = []
        for o, reason in zip(bracket, ("entrée", "objectif", "stop"), strict=True):
            o.account = self.account
            o.tif = "GTC"
            o.orderRef = order_reference(bracket_id, reason)
            registrations.append(PaperOrder(
                self.cfg.ibkr.client_id, o.orderId, o.parentId, o.orderRef, bracket_id, reason,
            ))
        self._register_orders(symbol, registrations)
        if precheck is not None and not await precheck():  # capital relu après toute écriture du journal
            return False
        # Dernier contrôle au plus près de la transmission, après préparation et enregistrement des ordres.
        if Path(self.cfg.risk.kill_switch_file).exists():
            log.warning("Bracket %s non transmis : kill switch apparu pendant la préparation", symbol)
            return False
        if not self.ready:
            log.warning("Bracket %s non transmis : connexion IBKR perdue pendant la préparation", symbol)
            return False
        for o in bracket:
            self.ib.placeOrder(con, o)
        log.info("Ordre bracket envoyé : %s", plan)
        return bracket_id  # identité du bracket : l'heure d'entrée enregistrée lui est rattachée

    def _register_orders(self, symbol, orders):
        if self.journal is not None:
            try:
                self.journal.register_paper_orders(self.account, symbol, orders)
            except sqlite3.Error:
                log.exception("Identité des ordres non journalisée ; attribution des exécutions indisponible")

    async def close(self, symbol: str, *, reason="fermeture forcée"):
        """Ferme la position du bot sur `symbol` : annule SES ordres (entrée, objectif, stop), attend les
        accusés, relit la position (exécutions tardives comprises), puis seulement envoie la sortie au marché.
        Retourne True si la sortie est envoyée ou inutile, False si elle doit être retentée."""
        if self.dry_run:
            return True
        return await self._exit(symbol, reason, self._bot_trades(await self._contract(symbol), ENTRY_EXIT_ROLES))

    async def _exit(self, symbol: str, reason: str, to_cancel: list) -> bool:
        if self.dry_run:
            return True
        if not self.ready:
            log.warning("Fermeture %s reportée : connexion IBKR non prête", symbol)
            return False
        con = await self._contract(symbol)
        if self._bot_trades(con, MARKET_EXIT_ROLES):
            log.info("Sortie au marché de %s déjà en cours, pas de 2e ordre", symbol)
            return False
        for t in to_cancel:
            if t.orderStatus.status != "PendingCancel":
                self.ib.cancelOrder(t.order)
        if not await self._cancellations_done(to_cancel):
            log.warning("Fermeture %s : annulations non confirmées, sortie au marché reportée", symbol)
            return False
        return await self._send_market_exit(symbol, con, reason)

    async def _cancellations_done(self, trades) -> bool:
        import asyncio

        waited = 0.0
        while any(t.orderStatus.status not in DONE for t in trades):
            if waited >= self.CANCEL_WAIT_S:
                return False
            await asyncio.sleep(0.2)
            waited += 0.2
        return True

    async def _send_market_exit(self, symbol: str, con, reason: str) -> bool:
        from ib_async import MarketOrder

        if not await self._resync():  # position relue après les annulations : exécutions tardives comprises
            return False
        qty = await self.position(symbol)
        # Revérifié APRÈS la relecture, juste avant l'envoi (aucune attente entre ce contrôle et placeOrder) :
        # la relecture a pu révéler une sortie déjà active, ou la liaison a pu tomber pendant qu'elle tournait.
        if not self.ready:
            log.warning("Fermeture %s reportée : liaison IBKR perdue pendant la relecture", symbol)
            return False
        if self._bot_trades(con, MARKET_EXIT_ROLES):
            log.info("Sortie au marché de %s révélée par la relecture, pas de 2e ordre", symbol)
            return False
        if qty:
            bracket_id = None
            if self.journal is not None:
                self._record_executions()
                try:
                    bracket_id = self.journal.paper_bracket_for_close(self.account, symbol, qty)
                except sqlite3.Error:
                    log.exception("Bracket introuvable dans le journal ; fermeture sans attribution")
            o = MarketOrder("SELL" if qty > 0 else "BUY", abs(qty), orderId=self.ib.client.getReqId())
            o.account = self.account
            o.orderRef = order_reference(bracket_id, reason)
            self._register_orders(symbol, [PaperOrder(
                self.cfg.ibkr.client_id, o.orderId, o.parentId, o.orderRef, bracket_id, reason,
            )])
            self.ib.placeOrder(con, o)
            log.info("Position %s fermée (%s unités)", symbol, qty)
        return True

    async def close_all(self, *, reason="fermeture forcée"):
        """Mise à plat du COMPTE (kill switch, perte journalière, marché fermé) : annule tous les ordres de
        ce client sur ce compte (pas de reqGlobalCancel, qui toucherait les autres comptes), puis ferme
        chaque position forex selon la même séquence que close()."""
        if self.dry_run:
            return True
        if not self.ready:
            return False
        own = [t for t in self._account_trades() if self._own(t) and self._bot_role(t) not in MARKET_EXIT_ROLES]
        for t in own:
            if t.orderStatus.status != "PendingCancel":
                self.ib.cancelOrder(t.order)
        done = True
        for p in self.ib.positions(self.account):
            if p.position and p.contract.secType == "CASH":
                symbol = p.contract.symbol + p.contract.currency
                con = await self._contract(symbol)
                done &= await self._exit(symbol, reason, [t for t in own if t.contract.conId == con.conId])
        return done and await self._cancellations_done(own)

    async def sleep(self, seconds: float):
        import asyncio

        self._record_executions()
        await asyncio.sleep(seconds)
        self._record_executions()


# --------------------------------------------------------------------------- Simulateur
class SimBroker:
    """Marché aléatoire pour tester toute la chaîne sans IBKR ni argent."""

    journal = None

    def __init__(self, cfg, seed: int = 7, start_equity: float = 1000.0, *, journal=None):
        self.cfg = cfg
        self.rng = random.Random(seed)
        self.account = "SIM"
        self.cash = start_equity
        self.now = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
        self.prices = {s: (150.0 if s.endswith("JPY") else 1.08) for s in cfg.market.symbols}
        self.prices.setdefault("EURUSD", 1.08)
        self.history: dict[str, list[Bar]] = {s: [] for s in cfg.market.symbols}
        self.pos: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.journal = journal
        self._pending_closures: list[ClosedTrade] = []
        for _ in range(120):
            self._tick()

    async def connect(self):
        log.info("Simulateur démarré (capital fictif %.0f EUR)", self.cash)

    async def disconnect(self):
        self._flush_closed_trades()

    def _flush_closed_trades(self):
        if self.journal is None:
            return
        try:
            while self._pending_closures:
                self.journal.closed_trade(self._pending_closures[0])
                self._pending_closures.pop(0)
        except Exception:
            log.exception("Clôture simulée non écrite ; nouvel essai au prochain relevé")

    def _tick(self):
        self.now += timedelta(minutes=1)
        for s in self.history:
            p0 = self.prices[s]
            pip = pip_size(s)
            path = [p0]
            for _ in range(4):
                path.append(path[-1] + self.rng.gauss(0, 1.2) * pip)
            self.prices[s] = path[-1]
            self.history[s].append(Bar(self.now.isoformat(), path[0], max(path), min(path), path[-1]))
            self.history[s] = self.history[s][-120:]
            self._check_exits(s, max(path), min(path))

    def _check_exits(self, s: str, hi: float, lo: float):
        p = self.pos.get(s)
        if not p:
            return
        long = p["units"] > 0
        hit_sl = lo <= p["sl"] if long else hi >= p["sl"]
        hit_tp = hi >= p["tp"] if long else lo <= p["tp"]
        if hit_sl or hit_tp:
            self._realize(s, p["sl"] if hit_sl else p["tp"], "stop" if hit_sl else "objectif")

    def _realize(self, s: str, price: float, why: str):
        p = self.pos.pop(s)
        quote = split(s)[1]
        conv = 1.0 if quote == "EUR" else 1 / self.prices.get(f"EUR{quote}", self.prices["EURUSD"])
        fee_eur = self.cfg.risk.round_trip_fee_eur  # même hypothèse tarifaire que le dimensionnement
        pnl = p["units"] * (price - p["entry"]) * conv - fee_eur
        self.cash += pnl
        self.trades.append({"symbol": s, "pnl": round(pnl, 2), "why": why})
        log.info("SIM %s fermé (%s) PnL %.2f EUR", s, why, pnl)
        if self.journal is not None:
            units = p["units"]
            self._pending_closures.append(ClosedTrade(
                "sim", self.account, p["trade_id"], s, "BUY" if units > 0 else "SELL",
                abs(units), p["entry"], p["entry_time"], price, self.now.isoformat(),
                why, fee_eur, round(pnl, 2), "simulé",
            ))
            self._flush_closed_trades()

    def step(self, minutes: int):
        for _ in range(minutes):
            self._tick()

    async def min_tick(self, symbol):
        return pip_size(symbol) / 2

    async def equity_eur(self):
        eq = self.cash
        for s, p in self.pos.items():
            conv = 1 / self.prices["EURUSD"] if s.endswith("USD") else 1.0
            eq += p["units"] * (self.prices[s] - p["entry"]) * conv
        return eq

    async def quote(self, symbol):
        half = 0.4 * pip_size(symbol)
        return self.prices[symbol] - half, self.prices[symbol] + half

    async def bars(self, symbol):
        return list(self.history[symbol])

    async def to_eur(self, ccy):
        return 1.0 if ccy == "EUR" else 1 / self.prices.get(f"EUR{ccy}", self.prices["EURUSD"])

    async def position(self, symbol):
        return self.pos.get(symbol, {}).get("units", 0)

    async def open_positions(self):
        return len(self.pos)

    async def protected_units(self, symbol, units):
        return abs(units) if self.pos.get(symbol, {}).get("sl") is not None else 0.0

    async def entry_time(self, symbol, units):
        p = self.pos.get(symbol, {})
        if not p.get("opened") and not p.get("bracket"):
            return None
        return p.get("opened"), p.get("bracket")

    async def is_flat(self):
        return not self.pos

    async def place_bracket(self, symbol, plan: OrderPlan, *, precheck=None):
        if precheck is not None and not await precheck():
            return False
        sign = 1 if plan.action == "BUY" else -1
        self.pos[symbol] = {"units": sign * plan.units, "entry": plan.entry_limit, "sl": plan.stop_loss,
                            "tp": plan.take_profit, "opened": self.now, "bracket": uuid4().hex}
        if self.journal is not None:
            self.pos[symbol].update(trade_id=uuid4().hex, entry_time=self.now.isoformat())
        return self.pos[symbol]["bracket"]

    async def close(self, symbol, *, reason="fermeture forcée"):
        if symbol in self.pos:
            bid, ask = await self.quote(symbol)
            price = bid if self.pos[symbol]["units"] > 0 else ask
            self._realize(symbol, price, reason if self.journal is not None else "fermeture")

    async def close_all(self, *, reason="fermeture forcée"):
        for s in list(self.pos):
            await self.close(s, reason=reason)

    async def sleep(self, seconds):
        self.step(max(1, int(seconds // 60)))
        self._flush_closed_trades()
