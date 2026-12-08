"""Boucle principale : données -> IA -> risque -> exécution."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from datetime import date, datetime, time, timezone
from pathlib import Path

from .broker import PaperOnlyError
from .config import Config
from .decision import BASELINE_STOP_PIPS, BreakoutDecider, ClaudeDecider, Decider, hold, unwrap_decider
from .features import previous_20_bar_range, summarize
from .fx import pip_size, split
from .journal import Journal
from .risk import AccountState, RiskManager

log = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo

    NEW_YORK = ZoneInfo("America/New_York")  # sous Windows : paquet tzdata (requirements.txt)
except Exception:  # fuseau introuvable : on bloque le trading plutôt que de deviner l'heure du rollover
    NEW_YORK = None

RETRY_FIRST_S = 5      # première reprise après une erreur ou une fermeture non confirmée
ERROR_RETRY_MAX_S = 300
FLATTEN_RETRY_MAX_S = 60


def _parse_hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def market_open(now: datetime, cfg: Config) -> tuple[bool, str]:
    """Forex : ouvert du dimanche ~22h UTC au vendredi ~21h UTC. Plages exclues en plus."""
    wd, t = now.weekday(), now.time()
    if wd == 5 or (wd == 6 and t < time(22, 15)):
        return False, "week-end"
    if wd == 4 and t >= _parse_hhmm(cfg.market.friday_close_utc):
        return False, "vendredi soir"
    for rng in cfg.market.no_trade_utc:
        a, b = (_parse_hhmm(x) for x in rng.split("-"))
        if a <= t <= b:
            return False, f"plage exclue {rng}"
    if cfg.market.rollover_ny:
        if NEW_YORK is None:
            return False, "fuseau America/New_York introuvable (pip install tzdata)"
        a, b = (_parse_hhmm(x) for x in cfg.market.rollover_ny.split("-"))
        if a <= now.astimezone(NEW_YORK).time() <= b:
            return False, f"rollover {cfg.market.rollover_ny} heure de New York"
    return True, ""


def reactivate_global_halt(state_path: str | Path) -> str:
    """Feu vert MANUEL après une perte globale (bot arrêté) : lève le SEUL verrou global et repart du capital
    actuel comme nouveau plus haut. Le verrou du jour (perte journalière, STOP) et une mise à plat non
    constatée restent en place. Un état ancien sans suivi global repart d'un suivi neuf."""
    p = Path(state_path)
    if not p.exists():
        raise SystemExit(f"Aucun état du risque ({p}) : rien à réactiver.")
    s = json.loads(p.read_text(encoding="utf-8"))
    g = s.get("global")
    if g is None:  # état antérieur au suivi global, jamais relu par le bot depuis la mise à jour
        g, reason = dict(_FRESH_GLOBAL), "état antérieur au suivi de la perte globale"
    elif not g.get("halt"):
        return "Aucune perte globale en cours : rien à réactiver."
    else:
        reason = g.get("reason", "")
        g["halt"], g["reason"] = False, ""
        if g.get("capital") is None:  # aucun relevé depuis le verrou : suivi neuf au prochain relevé
            g["high_water"] = None
        else:
            g["high_water"] = g["capital"]
    s["global"] = g
    _write_state(p, s)
    hw = g["high_water"]
    base = f"{hw:.2f} EUR" if hw is not None else "capital du prochain relevé"
    day = " Le verrou du jour reste actif jusqu'au lendemain." if s.get("halted") else ""
    return f"Perte globale réactivée (était : {reason}). Nouveau plus haut : {base}.{day}"


_FRESH_GLOBAL = {"raw_origin": None, "capital": None, "high_water": None, "halt": False, "reason": "",
                 "flow_adjust": 0.0}
MIGRATION_REASON = ("état du risque antérieur au suivi de la perte globale : vérifiez le compte puis "
                    "réactivez (run_bot.py --reactiver-perte-globale)")


def _opt_float(v):
    """Nombre fini ou None ; NaN, infini, booléen ou texte : état illisible."""
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ValueError(f"nombre fini attendu, obtenu {v!r}")
    return float(v)


def _finite(v) -> float:
    x = _opt_float(v)
    if x is None:
        raise ValueError("nombre attendu, obtenu None")
    return x


def declare_flow(state_path: str | Path, amount: float, journal: Journal | None = None,
                 *, today: date | None = None) -> str:
    """Déclare un dépôt (montant > 0) ou un retrait (< 0), BOT ARRÊTÉ : le montant sort du capital suivi, donc
    de la perte du jour et de la perte globale. Ne lève aucun verrou. Déclaré le jour d'un relevé, le bot met
    à plat et ne trade plus avant le lendemain (la référence du jour a pu inclure le mouvement)."""
    if not math.isfinite(amount) or amount == 0:
        raise SystemExit("Montant invalide : un nombre fini non nul (négatif pour un retrait).")
    p = Path(state_path)
    if not p.exists():
        raise SystemExit(f"Aucun état du risque ({p}) : lancez d'abord le bot.")
    s = json.loads(p.read_text(encoding="utf-8"))
    g = s.get("global")
    if g is None or g.get("raw_origin") is None:
        raise SystemExit("Aucun capital encore suivi dans cet état : rien à déclarer.")
    g["flow_adjust"] = _finite(g["flow_adjust"]) + amount
    g["capital"] = None  # recalculé au prochain relevé
    today = today or datetime.now(timezone.utc).date()
    locked = s.get("day") == today.isoformat()
    if locked:
        s["halted"] = s["flatten_pending"] = True
        s["stop_reason"] = "flux déclaré le jour même"
    _write_state(p, s)
    detail = f"déclaré manuellement : {amount:+.2f} EUR"
    if journal is not None:
        try:
            journal.event("account_flow", detail)
        except Exception:
            log.exception("Flux %s non journalisé", detail)
    day = " Aucun nouveau trade avant le lendemain." if locked else ""
    return f"Flux {detail}.{day}"


def _write_state(p: Path, data: dict):
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data))
        f.flush()
        os.fsync(f.fileno())  # écrit sur le disque avant de remplacer l'ancien état
    os.replace(tmp, p)


class Engine:
    def __init__(self, cfg: Config, broker, decider: Decider, journal: Journal, clock=None, *, publish_status=True,
                 on_intent=None, state_path: str | Path | None = None):
        self.cfg = cfg
        self.broker = broker
        self.decider = decider
        self.journal = journal
        self.risk = RiskManager(cfg.risk)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.on_intent = on_intent
        self.publish_status = publish_status
        self.day = None
        self.day_start_equity = 0.0
        self.trades_today = 0
        self.halted = False  # verrou du JOUR (perte journalière, STOP) ; le verrou global est séparé
        self.opened_at: dict[str, datetime] = {}
        self.opened_bracket: dict[str, str | None] = {}
        self.raw_day_start = 0.0
        # Perte globale : capital cumulé (même base que le dimensionnement), plus haut historique, verrou manuel.
        self.raw_origin: float | None = None  # capital brut du compte au tout premier relevé
        self.capital_last: float | None = None
        self.high_water: float | None = None
        self.global_halt = False
        self.global_halt_reason = ""
        self.flow_adjust = 0.0  # dépôts et retraits DÉCLARÉS, exclus du capital suivi (perte du jour et globale)
        self._tripped: str | None = None  # seuil franchi au point d'envoi : mise à plat à faire
        self.flatten_pending = False   # mise à plat demandée mais pas encore constatée sur un état frais
        self.flatten_lock_day: date | None = None  # jour où la mise à plat a été confirmée
        self.state_ok = True           # dernier enregistrement durable réussi ; sinon aucune ouverture
        self._stop_reason = ""
        self._not_ready_reported = False
        self._securing: set[str] = set()
        self._kill_handled = False     # STOP traité par le cycle qui vient de tourner
        self.state_path = Path(state_path) if state_path else None
        self._load_state()

    # ------------------------------------------------------------------ état persistant du jour
    def _load_state(self):
        """Reprend verrous, capital de référence, compteur et heures d'entrée après un redémarrage."""
        if not self.state_path or not self.state_path.exists():
            return
        try:
            s = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.day = date.fromisoformat(s["day"]) if s["day"] else None  # None : verrou posé avant le 1er relevé
            self.day_start_equity = _finite(s["day_start_equity"])
            self.raw_day_start = _finite(s["raw_day_start"])
            self.trades_today = int(s["trades_today"])
            self.halted = bool(s["halted"])
            self.flatten_pending = bool(s["flatten_pending"])
            lock_day = s.get("flatten_lock_day")
            if lock_day is not None:
                self.flatten_lock_day = date.fromisoformat(lock_day)
            elif s.get("carry_lock"):  # l'ancien indicateur ne stockait pas de date
                self.flatten_lock_day = self.clock().date()
            self._stop_reason = str(s.get("stop_reason", ""))
            g = s.get("global")
            if g is None:  # état ancien : la baisse passée est inconnue, on verrouille plutôt que de l'oublier
                self.global_halt, self.global_halt_reason = True, MIGRATION_REASON
                self._migrated = True
            else:
                self.raw_origin, self.capital_last = _opt_float(g["raw_origin"]), _opt_float(g["capital"])
                self.high_water, self.flow_adjust = _opt_float(g["high_water"]), _finite(g["flow_adjust"])
                if not isinstance(g["halt"], bool) or not isinstance(g["reason"], str):
                    raise ValueError("verrou global mal formé")
                self.global_halt, self.global_halt_reason = g["halt"], g["reason"]
            for symbol, pos in s["opened_at"].items():
                self.opened_at[symbol] = datetime.fromisoformat(pos["t"])
                self.opened_bracket[symbol] = pos.get("bracket")
        except Exception as e:  # mieux vaut refuser de démarrer que perdre un verrou
            raise RuntimeError(f"État du risque illisible ({self.state_path}) : {e}. "
                               "Vérifiez ce fichier ou supprimez-le en connaissance de cause.") from e
        if getattr(self, "_migrated", False):
            log.critical("%s", MIGRATION_REASON)
            self._event("global_halt", MIGRATION_REASON)

    def _save_state(self):
        if not self.state_path:
            return
        if self.day is None and not (self.halted or self.flatten_pending or self.global_halt):
            return  # rien à protéger avant le premier relevé
        data = {
            "day": self.day.isoformat() if self.day else None, "day_start_equity": self.day_start_equity,
            "raw_day_start": self.raw_day_start, "trades_today": self.trades_today,
            "halted": self.halted, "flatten_pending": self.flatten_pending, "stop_reason": self._stop_reason,
            "flatten_lock_day": self.flatten_lock_day.isoformat() if self.flatten_lock_day else None,
            "opened_at": {k: {"t": v.isoformat(), "bracket": self.opened_bracket.get(k)}
                          for k, v in self.opened_at.items()},
            "global": {"raw_origin": self.raw_origin, "capital": self.capital_last, "high_water": self.high_water,
                       "halt": self.global_halt, "reason": self.global_halt_reason, "flow_adjust": self.flow_adjust},
        }
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data))
            f.flush()
            os.fsync(f.fileno())  # écrit sur le disque avant de remplacer l'ancien état
        os.replace(tmp, self.state_path)

    def _persist(self) -> bool:
        """Enregistre l'état. En cas d'échec, plus aucune ouverture jusqu'au prochain enregistrement réussi ;
        les actions qui réduisent le risque (fermetures, annulations) restent permises."""
        try:
            self._save_state()
        except Exception as e:
            if self.state_ok:
                log.critical("État du risque non enregistré (%s) : ouvertures bloquées.", e)
                self._event("state_save_error", repr(e))
            self.state_ok = False
            return False
        self.state_ok = True
        return True

    def _event(self, kind: str, detail: str = ""):
        """Événement de journal qui ne bloque jamais une action de sécurité : une panne SQLite est consignée
        dans le log et ignorée (mise à plat, persistance et fermetures continuent)."""
        try:
            self.journal.event(kind, detail)
        except Exception:
            log.exception("Événement %s non journalisé (%s)", kind, detail)

    async def _send_gate(self, decision, acct: AccountState, prices: dict):
        """Capital relu au point d'envoi. Un seuil (jour ou global) franchi est posé, enregistré et mis à plat ;
        sinon le plan est recalculé sur ce capital. Retourne (plan, raison)."""
        adj = await self.broker.equity_eur() - self.flow_adjust
        cap = self.cfg.risk.sizing_capital_eur
        equity = cap + (adj - self.raw_day_start) if cap else adj
        self._update_drawdown(adj)
        fresh = AccountState(equity, acct.day_start_equity_eur, acct.trades_today, acct.open_positions,
                             global_room_eur=self._global_room())
        daily = self.risk.daily_loss_breached(fresh)
        if daily or self.global_halt:
            if daily:
                self.halted = True
            self.flatten_pending = True
            self._tripped = (self.global_halt_reason if self.global_halt
                             else f"perte journalière max ({equity - self.day_start_equity:.2f} EUR)")
            self._persist()
            return None, self._tripped
        return self.risk.plan(decision, fresh, **prices)

    def _global_room(self) -> float | None:
        """Perte encore possible avant le seuil global (EUR), None si non suivie."""
        if self.high_water is None or self.capital_last is None or self.high_water <= 0:
            return None
        return self.capital_last - self.high_water * (1 - self.cfg.risk.max_drawdown_pct / 100)

    def _update_drawdown(self, raw_equity: float):
        """Capital cumulé sur la base du dimensionnement (sizing_capital_eur + gains/pertes depuis le premier
        relevé, sans remise à zéro quotidienne) ; verrou si la baisse depuis le plus haut atteint le seuil."""
        if self.raw_origin is None:
            self.raw_origin = raw_equity
        cap = self.cfg.risk.sizing_capital_eur
        capital = cap + (raw_equity - self.raw_origin) if cap else raw_equity
        self.capital_last = capital
        self.high_water = capital if self.high_water is None else max(self.high_water, capital)
        if self.global_halt or self.high_water <= 0:
            return
        drawdown = (self.high_water - capital) / self.high_water * 100
        if drawdown >= self.cfg.risk.max_drawdown_pct:
            self.global_halt = True
            self.global_halt_reason = (f"perte globale max : {capital:.2f} EUR, -{drawdown:.1f} % depuis le plus haut "
                                       f"{self.high_water:.2f} EUR")
            log.critical("%s. Tout est fermé jusqu'à réactivation manuelle.", self.global_halt_reason)
            self._event("global_halt", self.global_halt_reason)

    async def _broker_opt(self, name: str, *args, default=None):
        """Méthode facultative du courtier (les courtiers de test peuvent ne pas l'avoir)."""
        fn = getattr(self.broker, name, None)
        return await fn(*args) if fn else default

    def _ready(self) -> bool:
        return getattr(self.broker, "ready", True)

    # ------------------------------------------------------------------ garde-fous
    def kill_switch_on(self) -> bool:
        return Path(self.cfg.risk.kill_switch_file).exists()

    def ai_budget_ok(self) -> tuple[bool, str]:
        now = self.clock()
        month = self.journal.spent_usd(now.strftime("%Y-%m"))
        day = self.journal.spent_usd(now.strftime("%Y-%m-%d"))
        if month >= self.cfg.ai.monthly_budget_usd:
            return False, f"budget IA mensuel atteint ({month:.2f} $)"
        if day >= self.cfg.ai.daily_budget_usd:
            return False, f"budget IA journalier atteint ({day:.2f} $)"
        return True, ""

    async def emergency_stop(self, why: str, *, reason="fermeture forcée", day_lock=True) -> bool:
        """Met le compte à plat puis le CONSTATE sur un état frais. Retourne True seulement dans ce cas.
        day_lock : pose le verrou du jour (perte journalière, STOP) ; False pour la perte globale, qui a le sien."""
        if day_lock:
            self.halted = True
        new_reason = why != self._stop_reason
        self._stop_reason = why
        # Mise à plat marquée EN ATTENTE et enregistrée AVANT le premier appel réseau et avant tout événement :
        # une interruption ou une panne du journal laisse un verrou sur disque. Un échec d'écriture n'empêche
        # pas la réduction du risque.
        was_pending = self.flatten_pending
        self.flatten_pending = True
        self._persist()
        if new_reason:
            log.critical("ARRÊT D'URGENCE : %s. Fermeture de toutes les positions.", why)
            self._event("emergency_stop", why)
        try:
            await self._broker_opt("ensure_connected")
            await self.broker.close_all(reason=reason)
            flat = await self._broker_opt("is_flat", default=None)
            if flat is None:
                flat = not await self.broker.open_positions()
            problem = "" if flat else "mise à plat non constatée sur un état frais"
        except PaperOnlyError:
            raise
        except Exception as e:
            flat, problem = False, repr(e)
        self.flatten_pending = not flat
        if flat:
            confirmed_day = self.clock().date()
            if self.halted:
                self.flatten_lock_day = confirmed_day
            self._persist()
            log.critical("Arrêt d'urgence terminé : aucune position ni ordre actif (%s).", why)
            if was_pending:  # clôt l'événement emergency_stop_pending
                self._event("emergency_stop_done", why)
        elif not was_pending:
            log.critical("Arrêt d'urgence NON confirmé (%s) : %s. Nouvel essai bientôt.", why, problem)
            self._event("emergency_stop_pending", f"{why} : {problem}")
        else:
            log.warning("Arrêt d'urgence toujours en attente : %s", problem)
        return flat

    # ------------------------------------------------------------------ cycle
    async def cycle(self) -> bool:
        """Un tour de boucle. Retourne False quand le bot doit s'arrêter."""
        try:
            return await self._cycle()
        finally:
            self._persist()

    async def _cycle(self) -> bool:
        if getattr(self.broker, "finished", False):  # fin des données (replay)
            await self.broker.close_all()
            return False
        self._kill_handled = False
        if self.kill_switch_on():  # prioritaire, même sans connexion
            self._kill_handled = True
            return not await self.emergency_stop("fichier kill switch présent", reason="kill switch")

        # Mise à plat non constatée : retentée à CHAQUE cycle, avant tout ce qui peut échouer (journal, capital...)
        # et que le fichier STOP soit encore là ou non.
        if self.flatten_pending:
            await self._resume_flatten()

        await self._broker_opt("ensure_connected")
        if not self._ready():
            if not self._not_ready_reported:
                log.warning("Connexion IBKR non synchronisée : aucune décision tant qu'elle ne l'est pas.")
                self._event("sync_pending")
                self._not_ready_reported = True
            return True
        self._not_ready_reported = False

        now = self.clock()
        raw = await self.broker.equity_eur()
        equity = raw - self.flow_adjust  # seuls les flux déclarés sont exclus
        self._update_drawdown(equity)
        cap = self.cfg.risk.sizing_capital_eur
        if cap:  # compte papier gonflé : on raisonne sur le capital réel (ex. 1000 EUR)
            if self.day == now.date() and self.day_start_equity:
                equity = cap + (equity - self.raw_day_start)
            else:
                self.raw_day_start = equity
                equity = cap
        if self.day != now.date():
            self.day, self.day_start_equity, self.trades_today = now.date(), equity, 0
            # Une mise à plat non constatée garde le verrou au-delà du changement de jour ;
            # la perte globale a son propre verrou, qui ne dépend pas du jour.
            self.halted = self.flatten_pending or self.flatten_lock_day == self.day
            log.info("Nouvelle journée, capital de départ %.2f EUR", equity)

        acct = AccountState(equity, self.day_start_equity, self.trades_today, await self.broker.open_positions(),
                            global_room_eur=self._global_room())
        is_open, why = market_open(now, self.cfg)
        if self.publish_status:
            note = ("perte globale max : réactivation manuelle nécessaire" if self.global_halt
                    else "arrêté pour la journée" if self.halted else ("" if is_open else f"marché fermé ({why})"))
            await self.write_status(equity, note, as_of=now)
        if self.global_halt:  # seul un feu vert manuel lève ce verrou (run_bot.py --reactiver-perte-globale)
            if self.risk.daily_loss_breached(acct) and not self.halted:
                # Seuil du jour franchi en même temps : mémorisé AVANT la liquidation commune, il survit à une
                # réactivation de la perte globale le même jour.
                self.halted = True
                log.critical("Perte journalière max franchie en même temps que la perte globale.")
            # Une mise à plat en attente a déjà été retentée en tête de cycle.
            if not self.flatten_pending and self._stop_reason != self.global_halt_reason:
                await self.emergency_stop(self.global_halt_reason, day_lock=False)
        elif self.risk.daily_loss_breached(acct) and not self.halted:
            await self.emergency_stop(f"perte journalière max ({equity - self.day_start_equity:.2f} EUR)")

        try:
            self.journal.equity(raw)
        except Exception:
            log.exception("Capital non journalisé : aucune nouvelle entrée pendant ce cycle.")
            return True
        if self.global_halt or self.halted:
            return True

        if not is_open:
            if acct.open_positions:  # positions ET entrées en attente (GTC) comptent
                await self.broker.close_all()
            log.info("Marché fermé (%s), attente.", why)
            return True

        for symbol in self.cfg.market.symbols:
            if not self._ready() or self.halted or self.global_halt:  # liaison coupée ou verrou posé en cours de cycle
                break
            await self.handle_symbol(symbol, acct)
        return True

    async def _resume_flatten(self):
        why = self._stop_reason or "reprise de la mise à plat"
        await self.emergency_stop(why, day_lock=not (self.global_halt and why == self.global_halt_reason))

    async def write_status(self, equity: float, note: str = "", *, as_of: datetime | None = None):
        """Publie le relevé à l'instant auquel les compteurs ont été évalués."""
        try:
            as_of = as_of if as_of is not None else self.clock()
            positions = {s: await self.broker.position(s) for s in self.cfg.market.symbols}
            status = {
                "ts": as_of.isoformat(timespec="seconds"),
                "mode": self.cfg.mode,
                "dry_run": self.cfg.dry_run,
                "equity_eur": round(equity, 2),
                "day_start_eur": round(self.day_start_equity, 2),
                "day_pnl_eur": round(equity - self.day_start_equity, 2),
                "trades_today": self.trades_today,
                "positions": positions,
                "halted": self.halted,
                "note": note,
            }
            p = Path(self.cfg.journal.sqlite_path).parent / "status.json"
            p.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
        except Exception as e:  # l'affichage ne doit jamais bloquer le trading
            log.debug("status.json non écrit : %s", e)

    async def _check_position(self, symbol: str, units: float) -> bool:
        """Date et vérifie une position. Retourne False si elle a été mise en sécurité ou est indéterminée."""
        # À chaque tour : première exécution de l'entrée du bracket courant (identité vérifiée par le courtier).
        # Sans exécution connue, l'heure enregistrée n'est reprise que si elle appartient au MÊME bracket ;
        # bracket inconnu ou différent : l'heure enregistrée est effacée (position alors mise en sécurité).
        found = await self._broker_opt("entry_time", symbol, units)
        t, bracket = found if found is not None else (None, None)
        if t is not None:
            if self.opened_at.get(symbol) != t:
                self._event("position_adopted", f"{symbol} {units} depuis {t.isoformat()}")
            self.opened_at[symbol], self.opened_bracket[symbol] = t, bracket
        elif bracket is None or self.opened_bracket.get(symbol) != bracket:
            if symbol in self.opened_at:
                log.warning("%s : heure enregistrée rattachée à un autre bracket (ou bracket inconnu), ignorée", symbol)
            self.opened_at.pop(symbol, None)
            self.opened_bracket.pop(symbol, None)
        protected = await self._broker_opt("protected_units", symbol, units)
        if protected is None:  # état non fiable : on ne présume pas la présence d'un stop
            log.warning("%s : protection de la position inconnue (état IBKR non fiable)", symbol)
            return False
        need = abs(units)
        why = None
        if symbol not in self.opened_at:
            why = "heure d'entrée inconnue"
        elif protected < need - 1e-9:
            why = f"stop actif couvrant {protected:g} sur {need:g} unités"
        elif protected > need + 1e-9 and not await self._broker_opt("pending_entries", symbol, default=0):
            why = f"stop surdimensionné ({protected:g} pour {need:g} unités) : risque de position inverse"
        if why is None:
            return True
        if self.cfg.dry_run:
            log.warning("%s : %s (dry_run : rien n'est envoyé)", symbol, why)
            return False
        if symbol not in self._securing:
            log.critical("%s : %s, mise en sécurité (fermeture).", symbol, why)
            self._event("position_secured", f"{symbol} {units} : {why}")
            self._securing.add(symbol)
        await self.broker.close(symbol, reason="fermeture forcée")
        return False

    async def _order_prices(self, symbol: str, bid: float, ask: float, pip: float) -> dict:
        base, quote = split(symbol)
        return dict(bid=bid, ask=ask, pip=pip, tick=await self.broker.min_tick(symbol),
                    quote_to_eur=await self.broker.to_eur(quote), base_to_eur=await self.broker.to_eur(base))

    async def handle_symbol(self, symbol: str, acct: AccountState):
        now = self.clock()
        units = await self.broker.position(symbol)
        if not units:
            self.opened_at.pop(symbol, None)
            self.opened_bracket.pop(symbol, None)
            self._securing.discard(symbol)
            if await self._broker_opt("pending_entries", symbol, default=0):
                # Entrée du bot non exécutée depuis le tour précédent : on l'annule et on n'en empile pas une 2e.
                # La capacité reste réservée (open_positions) tant qu'IBKR n'a pas confirmé l'annulation.
                sent = await self.broker.cancel_entries(symbol)
                if sent:
                    self._event("stale_entry_cancel", f"{symbol} {sent}")
                else:
                    log.warning("%s : entrée en attente (annulation déjà demandée, ou dry_run)", symbol)
                return
        elif not await self._check_position(symbol, units):
            return
        # Durée max de détention
        if units and symbol in self.opened_at:
            held = (now - self.opened_at[symbol]).total_seconds() / 60
            if held >= self.cfg.loop.max_holding_minutes:
                log.info("%s détenu %.0f min, fermeture.", symbol, held)
                if await self.broker.close(symbol, reason="durée max") is not False:
                    self._event("max_holding_close", symbol)
                return

        inner = unwrap_decider(self.decider)
        is_breakout = isinstance(inner, BreakoutDecider)
        if not is_breakout:
            ok, why = self.ai_budget_ok()
            if not ok:
                log.warning("%s : pas d'appel IA (%s)", symbol, why)
                return

        pip = pip_size(symbol)
        bid, ask = await self.broker.quote(symbol)
        bars = await self.broker.bars(symbol)
        min_bars = 21 if is_breakout else 30
        if len(bars) < min_bars:
            log.warning("%s : historique insuffisant", symbol)
            return
        market = summarize(symbol, bars, bid, ask, pip, self.cfg.market.bar_size)
        cal = getattr(self.cfg.market, "calendar_file", None)
        if cal:
            from .calendar import context as calendar_context
            market["economic_calendar"] = calendar_context(cal, now)
        position = {"units": units, "minutes_held": round((now - self.opened_at[symbol]).total_seconds() / 60) if symbol in self.opened_at else 0}

        if not units and (is_breakout or isinstance(inner, ClaudeDecider)):
            # Aperçu seulement : ces conversions ne servent jamais au plan ni à ses contrôles. S'il échoue,
            # la décision a lieu sans trade_terms (comme en v8) : Claude et la cassure répondent alors HOLD
            # à toute ouverture, et le plan relit de toute façon ses propres données après la décision.
            try:
                preview = await self._order_prices(symbol, bid, ask, pip)
                rc = self.cfg.risk
                atr_mult = getattr(rc, "atr_stop_mult", None)
                if atr_mult and market.get("atr14_pips"):
                    # Essai : stop de référence calé sur la volatilité (ATR14 x multiple), borné.
                    ref_stop = float(min(rc.max_stop_pips, max(rc.min_stop_pips, round(atr_mult * market["atr14_pips"]))))
                else:
                    ref_stop = BASELINE_STOP_PIPS
                market["trade_terms"] = self.risk.opening_terms(acct, ref_stop, **preview)
            except Exception as e:
                log.warning("%s : conditions d'ouverture indisponibles pour l'aperçu (%s)", symbol, e)
        if is_breakout:
            market["previous_20_bar_range"] = previous_20_bar_range(bars)

        decision, usage = await asyncio.to_thread(self.decider.decide, market, position)
        if usage:
            self.journal.cost(usage)

        intent = decision.action
        if units and intent in ("BUY", "SELL"):
            decision = hold("position déjà ouverte")
        if decision.action == "CLOSE":
            if units:
                await self.broker.close(symbol)
            self.journal.decision(symbol, decision, "fermeture" if units else "rien à fermer", market)
            return

        # Comme en v8 : cran de prix et conversions relus APRÈS la décision (l'appel IA peut durer).
        if is_breakout and decision.action == "HOLD":
            # La cassure n'ouvre rien : son HOLD est journalisé sans relire cran et conversions, même si
            # ces lectures échouent (même verdict que RiskManager.plan pour un HOLD).
            plan, verdict = None, "pas d'ouverture demandée"
        else:
            prices = await self._order_prices(symbol, bid, ask, pip)
            plan, verdict = self.risk.plan(decision, acct, **prices)
        if plan:
            # Capital et budgets revalidés : jamais plus grand que le plan initial.
            fresh_plan, fresh_verdict = await self._send_gate(decision, acct, prices)
            if fresh_plan is None:
                plan, verdict = None, f"bloqué au point d'envoi : {fresh_verdict}"
            elif fresh_plan.units < plan.units:
                plan = fresh_plan
        if plan:
            block = None
            if self.kill_switch_on():  # STOP créé pendant la préparation (appel IA, cotations...)
                block = "kill switch présent au moment de l'envoi"
            elif not self._ready():  # liaison coupée pendant l'appel IA
                block = "connexion IBKR non prête au moment de l'envoi"
            elif not self.state_ok:
                block = "état du risque non enregistrable"
            else:
                # Écriture anticipée : compteur et heure enregistrés AVANT l'envoi de l'ordre.
                self.trades_today += 1
                self.opened_at[symbol], self.opened_bracket[symbol] = now, None
                if not self._persist():
                    self.trades_today -= 1
                    self.opened_at.pop(symbol, None)
                    block = "état du risque non enregistrable"
            if block:
                plan, verdict = None, f"bloqué : {block}"
        self.journal.decision(symbol, decision, verdict, market)
        log.info("%s : IA=%s (conf %.2f) -> %s | %s", symbol, decision.action, decision.confidence, verdict, decision.reasoning)
        if plan and self.kill_switch_on():  # STOP apparu pendant l'écriture de l'état ou la journalisation
            self._event("order_blocked", f"{symbol} : kill switch")
            self.opened_at.pop(symbol, None)
            plan, verdict = None, "bloqué au point d'envoi : kill switch"
        if plan:
            # Le courtier appelle precheck après toute écriture du journal, puis refait les contrôles STOP et
            # connexion juste avant l'envoi.
            late_refusal = None

            async def precheck(planned=plan):
                nonlocal late_refusal
                fresh, why = await self._send_gate(decision, acct, prices)
                if fresh is not None and fresh.units >= planned.units:
                    return True
                late_refusal = why if fresh is None else "budget réduit"
                log.warning("%s : ordre non transmis, %s", symbol, late_refusal)
                return False

            sent = await self.broker.place_bracket(symbol, plan, precheck=precheck)
            if sent is False:
                reason = late_refusal or "refus du courtier"
                self._event("order_blocked", f"{symbol} : {reason}")  # compteur conservé : prudence
                self.opened_at.pop(symbol, None)
                plan, verdict = None, f"bloqué au point d'envoi : {reason}"
            else:
                if isinstance(sent, str):  # identité du bracket : l'heure enregistrée lui est rattachée
                    self.opened_bracket[symbol] = sent
                    self._persist()
                self.journal.order(symbol, plan, self.cfg.dry_run)
                acct.trades_today += 1
                acct.open_positions += 1
        if self._tripped:
            why, self._tripped = self._tripped, None
            await self.emergency_stop(why, day_lock=self.halted)
        if self.on_intent and intent in ("BUY", "SELL"):
            self.on_intent(now, symbol, intent, plan, decision.reasoning if units else verdict)

    async def _wait(self, seconds: float):
        """En temps réel, attente par tranches de 5 s, écourtée si le kill switch APPARAÎT pendant l'attente,
        ou supprimée s'il est apparu pendant le cycle sans avoir encore été traité."""
        if not getattr(self.broker, "realtime", False):
            await self.broker.sleep(seconds)  # simulateur : le temps simulé avance d'un bloc
            return
        stop_already = self.kill_switch_on()
        if stop_already and not self._kill_handled:
            return  # STOP créé pendant le cycle : traité au tour suivant, sans attendre
        left = seconds
        while left > 0:
            step = min(5, left)
            await self.broker.sleep(step)
            left -= step
            if not stop_already and self.kill_switch_on():
                break

    async def run(self, max_cycles: int | None = None):
        connect_error = None
        try:
            await self.broker.connect()
        except PaperOnlyError:
            raise
        except Exception as e:  # STOP ou non, on ne quitte pas : le cycle réessaie avec des pauses
            connect_error = e
        self._event("start", f"mode={self.cfg.mode} dry_run={self.cfg.dry_run}")
        if connect_error is not None:
            log.error("Première connexion impossible (%r) : nouvel essai au prochain tour.", connect_error)
            self._event("error", repr(connect_error))
        n = errors = 0
        interval = self.cfg.loop.decision_interval_seconds
        try:
            while max_cycles is None or n < max_cycles:
                n += 1
                try:
                    if not await self.cycle():
                        break
                    errors = errors + 1 if self.flatten_pending else 0
                except PaperOnlyError:
                    raise
                except Exception as e:  # une erreur ponctuelle ne doit pas tuer le bot
                    errors += 1
                    log.exception("Erreur dans le cycle : %s", e)
                    self._event("error", repr(e))
                if errors:  # reprises espacées : 5 s, 10 s, 20 s... sans marteler TWS ni attendre 15 min
                    cap = FLATTEN_RETRY_MAX_S if self.flatten_pending or self.kill_switch_on() else ERROR_RETRY_MAX_S
                    delay = min(interval, cap, RETRY_FIRST_S * 2 ** min(errors - 1, 10))
                else:
                    delay = interval
                await self._wait(delay)
        finally:
            self._event("stop")
            await self.broker.disconnect()
