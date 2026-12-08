"""Décision de trading par Claude (API Anthropic), avec sortie JSON garantie et suivi des coûts.

L'IA choisit seulement la DIRECTION, le stop et l'objectif en pips. La TAILLE de la position est
calculée par le gestionnaire de risque, jamais par l'IA.
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from inspect import getattr_static
from typing import Literal, Protocol

import anthropic
from pydantic import BaseModel, Field, ValidationError

from .config import AiCfg

log = logging.getLogger(__name__)

BASELINE_STOP_PIPS = 20.0

class Decision(BaseModel):
    action: Literal["BUY", "SELL", "HOLD", "CLOSE"]
    confidence: float = Field(ge=0, le=1)
    stop_loss_pips: float = Field(ge=0)
    take_profit_pips: float = Field(ge=0)
    reasoning: str


DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["BUY", "SELL", "HOLD", "CLOSE"]},
        "confidence": {"type": "number"},
        "stop_loss_pips": {"type": "number"},
        "take_profit_pips": {"type": "number"},
        "reasoning": {"type": "string"},
    },
    "required": ["action", "confidence", "stop_loss_pips", "take_profit_pips", "reasoning"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """Tu es le moteur de décision d'un bot de trading forex intraday (horizon : de quelques heures à deux jours).
On t'envoie un résumé du marché (prix, mouvements récents en pips, indicateurs, 30 dernières bougies clôturées ; bar_size donne leur durée)
et l'état de la position actuelle sur ce symbole.
Les champs sma20_minus_price_pips et sma60_minus_price_pips valent « moyenne mobile moins dernier prix » en pips.
Une valeur négative place la moyenne sous le dernier prix. Une valeur positive la place au-dessus.

Réponds par une seule décision :
- BUY ou SELL : ouvrir une position (seulement s'il n'y a pas de position ouverte sur ce symbole).
- CLOSE : fermer la position ouverte (seulement s'il y en a une).
- HOLD : ne rien faire. C'est le bon choix la plupart du temps : les frais et le spread coûtent cher
  sur un petit compte, n'ouvre une position que si le rapport gain/risque est nettement favorable.

Pour BUY/SELL, donne stop_loss_pips et take_profit_pips (distance au prix d'entrée, en pips), cohérents
avec la volatilité (atr14_pips) et le spread. Pour HOLD/CLOSE, mets 0 aux deux.
confidence est ta probabilité estimée que le trade atteigne son objectif avant son stop (0 à 1). Sois honnête
et calibré : sans signal clair, réponds HOLD avec une confiance basse.
Si aucune position n'est ouverte, lis market.trade_terms. round_trip_fee_eur est le coût estimé en euros par aller-retour
et risk_budget_eur le budget de perte au stop, frais compris. min_confidence est le seuil d'ouverture.
minimum_by_action_at_reference_stop donne, pour BUY et SELL au stop de référence, l'objectif minimal
en pips et son ratio objectif/stop, après frais, glissement du stop, taille et arrondis.
Pour BUY/SELL, stop_loss_pips doit être exactement reference_stop_pips et take_profit_pips doit
atteindre le minimum indiqué pour ce sens. Une proposition sous le minimum applicable sera refusée.
Réponds HOLD si le minimum est null, si le stop de référence est inadapté ou si tu ne peux pas
justifier cet objectif. Le gain net à l'objectif doit toujours atteindre au moins
min_net_reward_risk fois la perte au stop, tous deux frais compris. Préfère ATTENDRE (HOLD) si le
signal, le budget ou le gain net ne permettent pas ce trade. N'augmente pas la confiance pour franchir le seuil.
Si market.economic_calendar est présent : recent_releases liste les chiffres économiques publiés ces 72 dernières heures
(actual = chiffre publié, previous = chiffre précédent ; il n'y a pas de prévision d'analystes, donc pas de surprise
connue), upcoming_releases les publications prévues dans les 48 prochaines heures (le prix peut bouger fortement à ce moment).
Utilise-les pour juger la direction et le risque d'un trade, sans inventer de chiffres.
reasoning : une ou deux phrases en français."""


@dataclass
class Usage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    model: str


class Decider(Protocol):
    def decide(self, market: dict, position: dict) -> tuple[Decision, Usage | None]: ...


class ClaudeDecider:
    def __init__(self, cfg: AiCfg):
        self.cfg = cfg
        # Identifiants lus automatiquement : `ant auth login` ou variable ANTHROPIC_API_KEY.
        self.client = anthropic.Anthropic()

    def _cost(self, u) -> float:
        cache_read = getattr(u, "cache_read_input_tokens", 0) or 0
        cache_write = getattr(u, "cache_creation_input_tokens", 0) or 0
        return (
            u.input_tokens * self.cfg.price_input_per_mtok
            + cache_write * self.cfg.price_input_per_mtok * 1.25
            + cache_read * self.cfg.price_cache_read_per_mtok
            + u.output_tokens * self.cfg.price_output_per_mtok
        ) / 1_000_000

    def decide(self, market: dict, position: dict) -> tuple[Decision, Usage | None]:
        payload = json.dumps({"market": market, "position": position}, separators=(",", ":"))
        extra = {}
        if self.cfg.fallbacks and "haiku" not in self.cfg.model:
            # Si le modèle refuse une requête, l'API la relance sur un modèle de secours.
            extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        try:
            resp = self.client.beta.messages.create(
                model=self.cfg.model,
                max_tokens=self.cfg.max_tokens,
                system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": payload}],
                output_config={
                    "effort": self.cfg.effort,
                    "format": {"type": "json_schema", "schema": DECISION_SCHEMA},
                },
                **extra,
            )
        except anthropic.RateLimitError as e:
            log.warning("Limite de débit API atteinte : %s", e)
            return hold("Limite de débit API"), None
        except anthropic.APIStatusError as e:
            log.error("Erreur API Anthropic %s : %s", e.status_code, e)
            return hold(f"Erreur API {e.status_code}"), None
        except anthropic.APIConnectionError as e:
            log.error("Connexion à l'API Anthropic impossible : %s", e)
            return hold("API injoignable"), None

        u = resp.usage
        usage = Usage(
            input_tokens=u.input_tokens,
            output_tokens=u.output_tokens,
            cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
            cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
            cost_usd=self._cost(u),
            model=resp.model,
        )
        if resp.stop_reason == "refusal":
            return hold("Requête refusée par le modèle"), usage
        if resp.stop_reason == "max_tokens":
            return hold("Réponse tronquée (max_tokens)"), usage
        text = next((b.text for b in resp.content if b.type == "text"), "")
        decision = parse_decision(text)
        if decision.action in ("BUY", "SELL"):
            terms = market.get("trade_terms")
            if terms is None or decision.stop_loss_pips != terms["reference_stop_pips"]:
                return hold("stop différent du stop de référence"), usage
            minimum = terms["minimum_by_action_at_reference_stop"][decision.action]["target_pips"]
            if minimum is None or not math.isfinite(decision.take_profit_pips) or decision.take_profit_pips < minimum:
                return hold("objectif inférieur au minimum net de frais ou indisponible"), usage
        return decision, usage


def hold(reason: str) -> Decision:
    return Decision(action="HOLD", confidence=0, stop_loss_pips=0, take_profit_pips=0, reasoning=reason)


def unwrap_decider(decider):
    """Décideur réel derrière d'éventuelles enveloppes (attribut `inner`, ex. ReplayDecider du backtest).
    À utiliser pour les tests de type : isinstance(unwrap_decider(d), ClaudeDecider)."""
    while getattr_static(decider, "inner", None) is not None:
        decider = decider.inner
    return decider


def parse_decision(text: str) -> Decision:
    try:
        return Decision.model_validate_json(text)
    except ValidationError as e:
        log.error("Réponse IA invalide : %s", e)
        return hold("Réponse IA invalide")


class RandomDecider:
    """Décideur aléatoire pour le mode simulation (aucun coût API)."""

    def __init__(self, seed: int = 1, stop_pips: float = 20, reward_risk: float = 1.5, close_prob: float = 0.1):
        import random

        self.rng = random.Random(seed)
        self.stop_pips, self.take_profit_pips, self.close_prob = stop_pips, round(stop_pips * reward_risk, 1), close_prob

    def decide(self, market: dict, position: dict) -> tuple[Decision, Usage | None]:
        if position.get("units"):
            act = "CLOSE" if self.rng.random() < self.close_prob else "HOLD"
            return Decision(action=act, confidence=0.5, stop_loss_pips=0, take_profit_pips=0, reasoning="aléatoire"), None
        r = self.rng.random()
        if r < 0.15:
            return Decision(action="BUY", confidence=0.7, stop_loss_pips=self.stop_pips, take_profit_pips=self.take_profit_pips, reasoning="aléatoire"), None
        if r < 0.30:
            return Decision(action="SELL", confidence=0.7, stop_loss_pips=self.stop_pips, take_profit_pips=self.take_profit_pips, reasoning="aléatoire"), None
        return hold("aléatoire"), None


class BreakoutDecider:
    """Ouvre uniquement sur une clôture hors du canal des 20 bougies précédentes."""

    def decide(self, market: dict, position: dict) -> tuple[Decision, Usage | None]:
        if position.get("units"):
            return hold("position déjà ouverte"), None
        channel = market.get("previous_20_bar_range")
        if channel is None:
            return hold("historique de cassure insuffisant"), None
        close = market["last_close"]
        if close > channel["high"]:
            action = "BUY"
        elif close < channel["low"]:
            action = "SELL"
        else:
            return hold("aucune cassure en clôture"), None
        terms = market.get("trade_terms")
        if terms is None:
            return hold("conditions d'ouverture indisponibles"), None
        target = terms["minimum_by_action_at_reference_stop"][action]["target_pips"]
        if target is None:
            return hold("objectif indisponible pour le stop de référence"), None
        return Decision(
            action=action,
            confidence=terms["min_confidence"],
            stop_loss_pips=BASELINE_STOP_PIPS,
            take_profit_pips=target,
            reasoning="cassure en clôture des 20 bougies précédentes",
        ), None
