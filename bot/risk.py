"""Gestionnaire de risque : il a le dernier mot sur chaque ordre."""
from __future__ import annotations

import math
from dataclasses import dataclass

from .config import RiskCfg
from .decision import Decision
from .fx import round_to_tick

MAX_CONVERSION_GAP = 0.02  # écart toléré entre prix de la paire et conversions vers l'EUR
EPS = 1e-9                 # tolérance des comparaisons en virgule flottante


def _positive(x: float) -> bool:
    return math.isfinite(x) and x > 0


def _net_gain(units: int, entry: float, target: float, quote_to_eur: float, fees: float) -> float:
    return units * abs(target - entry) * quote_to_eur - fees


@dataclass
class OrderPlan:
    action: str          # BUY / SELL
    units: int
    entry_limit: float
    stop_loss: float
    take_profit: float
    risk_eur: float
    notional_eur: float


@dataclass
class AccountState:
    equity_eur: float
    day_start_equity_eur: float
    trades_today: int
    open_positions: int
    global_room_eur: float | None = None  # marge restante avant la perte globale max (None : non suivie)


class RiskManager:
    def __init__(self, cfg: RiskCfg):
        self.cfg = cfg

    def daily_loss_breached(self, acct: AccountState) -> bool:
        if acct.day_start_equity_eur <= 0:
            # Sans référence positive, la perte en pourcentage est indéterminée.
            return False
        loss_pct = (acct.day_start_equity_eur - acct.equity_eur) / acct.day_start_equity_eur * 100
        return loss_pct >= self.cfg.max_daily_loss_pct

    def risk_budget_eur(self, acct: AccountState) -> float:
        c = self.cfg
        day_floor = acct.day_start_equity_eur * (1 - c.max_daily_loss_pct / 100)
        budget = min(acct.equity_eur * c.risk_per_trade_pct / 100, acct.equity_eur - day_floor)
        if acct.global_room_eur is not None:
            budget = min(budget, acct.global_room_eur)
        return budget

    def opening_terms(self, acct: AccountState, stop_pips: float, **prices) -> dict:
        """Calcule les deux objectifs de référence avec les mêmes garde-fous qu'un plan."""
        c = self.cfg
        minimums = {}
        for action in ("BUY", "SELL"):
            decision = Decision(action=action, confidence=c.min_confidence, stop_loss_pips=stop_pips,
                                take_profit_pips=0, reasoning="objectif de référence")
            try:
                plan, _ = self._plan(decision, acct, find_minimum=True, **prices)
            except (OverflowError, ZeroDivisionError, ValueError):
                plan = None
            target = None
            if plan is not None:
                actual_pips = round(abs(plan.take_profit - plan.entry_limit) / prices["pip"], 10)
                target = max(stop_pips * c.min_reward_risk, actual_pips)
            minimums[action] = {
                "target_pips": target,
                "target_stop_ratio": None if target is None else round(target / stop_pips, 10),
            }
        return {
            "round_trip_fee_eur": c.round_trip_fee_eur,
            "risk_budget_eur": round(max(0.0, self.risk_budget_eur(acct)), 8),
            "risk_per_trade_pct": c.risk_per_trade_pct,
            "min_confidence": c.min_confidence,
            "min_net_reward_risk": c.min_reward_risk,
            "stop_slippage_pips": c.stop_slippage_pips,
            "allowed_stop_pips": [c.min_stop_pips, c.max_stop_pips],
            "reference_stop_pips": stop_pips,
            "minimum_by_action_at_reference_stop": minimums,
        }

    def plan(self, d: Decision, acct: AccountState, **prices) -> tuple[OrderPlan | None, str]:
        """Retourne (plan, raison). plan=None si l'ordre est refusé.
        Un débordement de calcul (valeurs finies mais démesurées) est un refus, jamais une exception."""
        try:
            return self._plan(d, acct, **prices)
        except (OverflowError, ZeroDivisionError, ValueError) as e:
            return None, f"calcul hors limites ({type(e).__name__})"

    def _plan(
        self,
        d: Decision,
        acct: AccountState,
        *,
        bid: float,
        ask: float,
        pip: float,
        tick: float,
        quote_to_eur: float,
        base_to_eur: float,
        find_minimum: bool = False,
    ) -> tuple[OrderPlan | None, str]:
        c = self.cfg
        if d.action not in ("BUY", "SELL"):
            return None, "pas d'ouverture demandée"
        if acct.day_start_equity_eur <= 0:
            return None, "capital de début de journée invalide"
        if not all(_positive(x) for x in (bid, ask, pip, tick, quote_to_eur, base_to_eur)) or bid > ask:
            return None, "prix ou conversion invalide"
        if not all(math.isfinite(x) for x in (d.confidence, d.stop_loss_pips, d.take_profit_pips)):
            return None, "valeurs de l'IA non finies"
        # 1 unité de base vaut (prix de la paire) unités de cotation : les deux conversions doivent concorder.
        if abs((bid + ask) / 2 * quote_to_eur / base_to_eur - 1) > MAX_CONVERSION_GAP:
            return None, "conversions de devises incohérentes avec le prix"
        if self.daily_loss_breached(acct):
            return None, "perte journalière max atteinte"
        if acct.trades_today >= c.max_trades_per_day:
            return None, "nombre max de trades du jour atteint"
        if acct.open_positions >= c.max_open_positions:
            return None, "nombre max de positions ouvertes atteint"
        if d.confidence < c.min_confidence:
            return None, f"confiance {d.confidence:.2f} < {c.min_confidence}"
        spread_pips = (ask - bid) / pip
        if spread_pips > c.max_spread_pips:
            return None, f"spread {spread_pips:.1f} pips trop large"
        if not (c.min_stop_pips <= d.stop_loss_pips <= c.max_stop_pips):
            return None, f"stop {d.stop_loss_pips} pips hors bornes [{c.min_stop_pips}, {c.max_stop_pips}]"
        if not find_minimum and d.take_profit_pips < d.stop_loss_pips * c.min_reward_risk:
            return None, "rapport gain/risque insuffisant"

        slip = c.entry_slippage_pips * pip
        direction = 1 if d.action == "BUY" else -1
        price = ask if direction == 1 else bid
        entry = round_to_tick(price + direction * slip, tick)
        sl = round_to_tick(entry - direction * d.stop_loss_pips * pip, tick)
        tp = None if find_minimum else round_to_tick(entry + direction * d.take_profit_pips * pip, tick)

        # Les garde-fous s'appliquent aux niveaux réellement envoyés, après arrondi au pas de cotation.
        if not (_positive(entry) and _positive(sl) and direction * (entry - sl) > 0):
            return None, "niveaux invalides après arrondi au pas de cotation"
        if tp is not None and not (_positive(tp) and direction * (tp - entry) > 0):
            return None, "niveaux invalides après arrondi au pas de cotation"
        stop_dist = abs(entry - sl)
        if not (c.min_stop_pips - EPS <= stop_dist / pip <= c.max_stop_pips + EPS):
            return None, f"stop arrondi {stop_dist / pip:.2f} pips hors bornes"
        if tp is not None:
            ratio = abs(tp - entry) / stop_dist
            if ratio < c.min_reward_risk - EPS:
                return None, f"rapport gain/risque arrondi {ratio:.4f} < {c.min_reward_risk}"

        # Perte en EUR si le stop est touché = unités x (distance + glissement du stop) x (cotation -> EUR)
        # + frais aller-retour. L'entrée inclut déjà son glissement (prix limite = prix + entry_slippage_pips).
        risk_budget = self.risk_budget_eur(acct)
        fees = c.round_trip_fee_eur
        if fees >= risk_budget:
            return None, f"frais aller-retour ({fees:.2f} EUR) ≥ budget de risque ({risk_budget:.2f} EUR)"
        loss_per_unit = (stop_dist + c.stop_slippage_pips * pip) * quote_to_eur
        units = int((risk_budget - fees) / loss_per_unit)
        # Plafond de levier
        max_units_lev = int(acct.equity_eur * c.max_leverage / base_to_eur)
        units = min(units, max_units_lev)
        if units < 1:
            return None, "taille calculée nulle"
        risk_eur = units * loss_per_unit + fees  # perte totale au stop, frais compris
        if units * loss_per_unit < 0.01:
            return None, "risque calculé nul"
        # Filtre « objectif net de frais » : gain net à l'objectif >= min_reward_risk x perte nette au stop.
        # Frais aller-retour des deux côtés ; glissement d'entrée déjà dans le prix d'entrée (les deux côtés),
        # glissement du stop côté perte ; l'objectif est un ordre limite (pas de glissement).
        min_net_gain = c.min_reward_risk * risk_eur
        if tp is None:
            min_distance = max(tick, c.min_reward_risk * stop_dist,
                               (min_net_gain + fees) / (units * quote_to_eur))
            distance = math.ceil(min_distance / tick - EPS) * tick
            tp = round_to_tick(entry + direction * distance, tick)
            # Un seuil exact peut tomber sous la tolérance monétaire après l'arrondi du prix.
            if _net_gain(units, entry, tp, quote_to_eur, fees) < min_net_gain - EPS:
                tp = round_to_tick(entry + direction * (distance + tick), tick)
            if not (_positive(tp) and direction * (tp - entry) > 0):
                return None, "niveaux invalides après arrondi au pas de cotation"
        net_gain = _net_gain(units, entry, tp, quote_to_eur, fees)
        if net_gain < min_net_gain - EPS:
            return None, (f"objectif net de frais insuffisant : gain net {net_gain:+.2f} EUR < "
                          f"{c.min_reward_risk:g} x perte nette {risk_eur:.2f} EUR")
        notional = units * base_to_eur
        return OrderPlan(d.action, units, entry, sl, tp, round(risk_eur, 2), round(notional, 2)), "ok"
