"""Vérifie l'installation : connexion TWS papier, compte, données, et un appel Claude (~0,01 $)."""
import asyncio

from bot.broker import IbkrBroker
from bot.config import load_config
from bot.decision import ClaudeDecider
from bot.features import summarize
from bot.fx import pip_size


async def main():
    cfg = load_config("config.yaml")
    sym = cfg.market.symbols[0]
    b = IbkrBroker(cfg, dry_run=True)
    await b.connect()  # refuse tout compte qui n'est pas papier (DU...)
    print("Compte papier :", b.account)
    print("Capital (NetLiquidation) :", await b.equity_eur(), cfg.ibkr.account_currency)
    bars = await b.bars(sym)
    print(f"{sym} : {len(bars)} bougies, dernière {bars[-1].time} close {bars[-1].close}")
    await b.disconnect()
    pip = pip_size(sym)
    last = bars[-1].close
    market = summarize(sym, bars, last - 0.3 * pip, last + 0.3 * pip, pip)
    d, u = ClaudeDecider(cfg.ai).decide(market, {"units": 0})
    print("Décision Claude :", d.action, d.confidence, d.reasoning)
    if u:
        print(f"Coût de l'appel : {u.cost_usd:.4f} $ ({u.input_tokens} in / {u.output_tokens} out, modèle {u.model})")


asyncio.run(main())
