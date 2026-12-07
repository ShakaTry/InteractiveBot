"""Reconstitution des positions papier à partir des exécutions Forex."""
from __future__ import annotations

from base64 import urlsafe_b64encode
from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby
from datetime import timezone
from decimal import Decimal
from typing import NamedTuple
from uuid import uuid4

from .fx import split


ORDER_ROLES = {
    "entrée": "E",
    "objectif": "T",
    "stop": "S",
    "durée max": "D",
    "fermeture forcée": "F",
    "kill switch": "K",
}


def new_bracket_id() -> str:
    return urlsafe_b64encode(uuid4().bytes).decode("ascii").rstrip("=")


def order_reference(bracket_id: str | None, reason: str) -> str:
    suffix = ORDER_ROLES[reason]
    if bracket_id is None:
        return f"IB3:{new_bracket_id()}:U{suffix}"
    return f"IB3:{bracket_id}:{suffix}"


class PaperOrder(NamedTuple):
    client_id: int
    order_id: int
    parent_id: int
    order_ref: str
    bracket_id: str | None
    reason: str

    @property
    def key(self):
        return self.client_id, self.order_id, self.order_ref


class ClosedTrade(NamedTuple):
    mode: str
    account: str
    trade_id: str
    symbol: str
    side: str
    units: float
    entry_price: float
    entry_time: str
    exit_price: float
    exit_time: str
    reason: str
    fee_eur: float | None
    pnl_eur: float | None
    valuation: str


class PaperFill(NamedTuple):
    symbol: str
    exec_key: str
    revision: int
    time: str
    side: str
    units: str
    price: str
    kind: str
    fee: str | None
    fee_currency: str | None
    client_id: int | None
    order_id: int | None
    perm_id: int | None
    order_ref: str | None
    cum_units: str | None

    @property
    def order_key(self):
        return self.client_id, self.order_id, self.order_ref

    @classmethod
    def from_ibkr(cls, fill):
        ex, contract, report = fill.execution, fill.contract, fill.commissionReport
        if contract.secType != "CASH" or not ex.execId or ex.side not in ("BOT", "SLD"):
            return None
        if ex.shares is None or ex.price is None or ex.time.utcoffset() is None:
            return None
        units, price = Decimal(str(ex.shares)), Decimal(str(ex.price))
        if not (units.is_finite() and price.is_finite() and units > 0 and price > 0):
            return None

        root, _, revision = ex.execId.rpartition(".")
        key, version = (root, int(revision)) if root and revision.isdecimal() else (ex.execId, 0)
        cum_units = ex.cumQty
        if cum_units is not None and not Decimal(str(cum_units)).is_finite():
            cum_units = None
        kind = "manuelle" if ex.orderId == 0 else "indéterminée"

        fee = report.commissionAndFees
        if report.execId != ex.execId or fee is None or not Decimal(str(fee)).is_finite():
            fee = None
        return cls(
            contract.symbol + contract.currency, key, version,
            ex.time.astimezone(timezone.utc).isoformat(timespec="microseconds"),
            "BUY" if ex.side == "BOT" else "SELL", str(units), str(price), kind,
            str(fee) if fee is not None else None, report.currency if fee is not None else None,
            ex.clientId, ex.orderId, ex.permId or None, ex.orderRef or None,
            str(cum_units) if cum_units is not None else None,
        )


def fee_in_eur(fill: PaperFill, price: Decimal) -> Decimal | None:
    if fill.fee is None:
        return None
    amount = Decimal(fill.fee)
    base, quote = split(fill.symbol)
    if not amount or fill.fee_currency == "EUR":
        return amount
    if base == "EUR" and fill.fee_currency == quote:
        return amount / price
    if quote == "EUR" and fill.fee_currency == base:
        return amount * price
    return None


@dataclass
class PaperPosition:
    opening: PaperFill
    entered: Decimal = Decimal(0)
    exited: Decimal = Decimal(0)
    entry_value: Decimal = Decimal(0)
    exit_value: Decimal = Decimal(0)
    fees: Decimal = Decimal(0)
    fees_known: bool = True
    conversion_estimated: bool = False

    def add_fee(self, fill, price):
        fee = fee_in_eur(fill, price)
        if fee is None:
            self.fees_known = False
        else:
            self.fees += fee
            self.conversion_estimated |= bool(fee and fill.fee_currency != "EUR")

    def closed(self, account, bracket_id, fill, reason):
        base, quote = split(fill.symbol)
        entry_price = self.entry_value / self.entered
        exit_price = self.exit_value / self.exited
        gross = self.exit_value - self.entry_value
        if self.opening.side == "SELL":
            gross = -gross

        source = "exécutions"
        if base == "EUR":
            gross /= exit_price
            source = "conversion estimée"
        if self.conversion_estimated:
            source = "conversion estimée"

        fee_eur = float(round(self.fees, 2)) if self.fees_known else None
        pnl_eur = None
        if fee_eur is not None and (quote == "EUR" or base == "EUR"):
            pnl_eur = float(round(gross - self.fees, 2))
        return ClosedTrade(
            "paper", account, bracket_id, fill.symbol, self.opening.side,
            float(self.entered), float(entry_price), self.opening.time, float(exit_price),
            fill.time, reason,
            fee_eur, pnl_eur, source if pnl_eur is not None else "indisponible",
        )


class PaperReconciliation(NamedTuple):
    closed: list[ClosedTrade]
    open_units: dict[str, Decimal]
    alerts: dict[str, str]


def reconcile_paper(account: str, fills: list[PaperFill], orders: list[PaperOrder]) -> PaperReconciliation:
    """Rapproche par ordre enregistré, puis par bracket, sans inférer de FIFO."""
    result = PaperReconciliation([], {}, {})
    registered = {order.key: order for order in orders}
    groups = defaultdict(list)
    unassigned = []
    for fill in fills:
        order = registered.get(fill.order_key)
        if order is not None and order.bracket_id is not None:
            groups[order.bracket_id].append((fill, order))
        else:
            unassigned.append(fill)
            if order is not None or (fill.order_ref or "").startswith("IB3:"):
                result.alerts[f"execution:{fill.exec_key}"] = "Ordre sans lien vérifié avec un bracket"

    for bracket_id, group in groups.items():
        alert_key = f"bracket:{bracket_id}"
        entries = [(fill, order) for fill, order in group if order.reason == "entrée"]
        exits = [(fill, order) for fill, order in group if order.reason != "entrée"]
        if not entries:
            result.alerts[alert_key] = "Exécution de sortie connue, entrée manquante"
            continue

        opening, entry_order = min(entries, key=lambda row: row[0].time)
        if not valid_order_history(group, entry_order, opening.side):
            result.alerts[alert_key] = "Identité, sens ou quantité cumulée incohérents ; rapprochement suspendu"
            continue

        position = PaperPosition(opening)
        chronological = sorted(group, key=lambda row: row[0].time)
        for _, simultaneous in groupby(chronological, key=lambda row: row[0].time):
            for fill, order in simultaneous:
                units, price = Decimal(fill.units), Decimal(fill.price)
                if order.reason == "entrée":
                    position.entered += units
                    position.entry_value += units * price
                else:
                    position.exited += units
                    position.exit_value += units * price
                position.add_fee(fill, price)
            # Les entrées horodatées au même instant sont disponibles pour les sorties de ce groupe.
            if position.exited > position.entered:
                result.alerts[alert_key] = "Sortie antérieure à l’entrée ou quantité d’entrée manquante"
                break
        if alert_key in result.alerts:
            continue

        last_exit = max((fill.time for fill, _ in exits), default=None)
        is_closed = position.exited == position.entered
        ambiguous = [
            fill for fill in unassigned
            if fill.side != opening.side and fill.time >= opening.time
            and (not is_closed or fill.time <= last_exit)
        ]
        if ambiguous:
            for fill in ambiguous:
                result.alerts[f"execution:{fill.exec_key}"] = "Sortie possible sans lien vérifié avec un bracket"
            continue

        if is_closed:
            last = [(fill, order) for fill, order in exits if fill.time == last_exit]
            reasons = {order.reason for _, order in last}
            reason = reasons.pop() if len(reasons) == 1 else "motifs multiples au même instant"
            result.closed.append(position.closed(account, bracket_id, last[0][0], reason))
        else:
            quantity = position.entered - position.exited
            result.open_units[bracket_id] = quantity if opening.side == "BUY" else -quantity

    return result


def valid_order_history(group, entry_order, entry_side) -> bool:
    by_order = defaultdict(list)
    for fill, order in group:
        if order.reason == "entrée":
            if order != entry_order or order.parent_id or fill.side != entry_side:
                return False
        elif fill.side == entry_side:
            return False
        elif order.reason in ("stop", "objectif") and order.parent_id != entry_order.order_id:
            return False
        by_order[order].append(fill)
    for fills in by_order.values():
        perm_ids = {fill.perm_id for fill in fills if fill.perm_id}
        if len(perm_ids) > 1:
            return False
        quantity = Decimal(0)
        by_time = sorted(fills, key=lambda fill: fill.time)
        for _, simultaneous in groupby(by_time, key=lambda fill: fill.time):
            batch = list(simultaneous)
            quantity += sum(Decimal(fill.units) for fill in batch)
            cumulative = [Decimal(fill.cum_units) for fill in batch if fill.cum_units is not None]
            if cumulative and max(cumulative) != quantity:
                return False
    return True
