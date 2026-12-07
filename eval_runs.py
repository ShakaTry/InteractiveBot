"""Lance backtest.py sur plusieurs graines (décideur aléatoire, gratuit) et calcule les indicateurs.

    python -B eval_runs.py --csv data/history/EURUSD.csv --seeds 1-20 --out results/real_fixed [options backtest]

Toute option inconnue est transmise telle quelle à backtest.py (ex. --spread 0.6 --fee 3.8 --bar-minutes 5).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics as st
import subprocess
import sys
from contextlib import closing
from pathlib import Path


def metrics(db: Path, fee: float) -> dict:
    trades = json.loads(db.with_suffix(".trades.json").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as c:
        eq = [r[0] for r in c.execute("SELECT equity_eur FROM equity ORDER BY rowid")]
        cost = c.execute("SELECT COALESCE(SUM(cost_usd),0) FROM api_costs").fetchone()[0]
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    # Courbe de capital : relevés de cycle + capital final (après la dernière clôture)
    curve = [1000.0] + eq + [1000.0 + sum(pnls)]
    peak, mdd = curve[0], 0.0
    for v in curve:
        peak = max(peak, v)
        mdd = max(mdd, peak - v)
    why = {}
    for t in trades:
        why[t["why"]] = why.get(t["why"], 0) + 1
    return {
        "trades": len(pnls),
        "net_eur": round(sum(pnls), 2),
        "win_rate": round(len(wins) / len(pnls), 3) if pnls else None,
        "avg_win": round(st.mean(wins), 2) if wins else None,
        "avg_loss": round(st.mean(losses), 2) if losses else None,
        "max_dd_eur": round(mdd, 2),
        "fees_eur": round(len(pnls) * fee, 2),
        "gross_before_fees": round(sum(pnls) + len(pnls) * fee, 2),
        "ai_cost_usd": round(cost, 4),
        "exits": why,
    }


def parse_seeds(s: str) -> list[int]:
    if "-" in s:
        a, b = s.split("-")
        return list(range(int(a), int(b) + 1))
    return [int(x) for x in s.split(",")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True)
    ap.add_argument("--seeds", default="1-20")
    ap.add_argument("--out", required=True)
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent), help="dossier contenant backtest.py")
    ap.add_argument("--fee", type=float, default=3.8)
    args, rest = ap.parse_known_args()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    rows = []
    for seed in parse_seeds(args.seeds):
        db = out / f"seed{seed}.sqlite"
        cmd = [sys.executable, "-B", "-X", "utf8", str(Path(args.root) / "backtest.py"), "--csv", str(Path(args.csv).resolve()),
               "--seed", str(seed), "--fee", str(args.fee), "--db", str(db), *rest]
        r = subprocess.run(cmd, cwd=args.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        if r.returncode:
            print(r.stdout[-3000:], file=sys.stderr)
            raise SystemExit(f"échec graine {seed}")
        m = metrics(db, args.fee)
        m["seed"] = seed
        rows.append(m)
        print(json.dumps(m, ensure_ascii=False))
    nets = [r["net_eur"] for r in rows]
    allp = []
    for seed in parse_seeds(args.seeds):
        allp += [t["pnl"] for t in json.loads((out / f"seed{seed}.trades.json").read_text(encoding="utf-8"))]
    w = [p for p in allp if p > 0]
    l = [p for p in allp if p <= 0]
    summary = {
        "runs": len(rows),
        "args": rest,
        "net_mean": round(st.mean(nets), 2),
        "net_median": round(st.median(nets), 2),
        "net_sd": round(st.stdev(nets), 2) if len(nets) > 1 else 0,
        "net_min": min(nets), "net_max": max(nets),
        "share_runs_positive": round(sum(n > 0 for n in nets) / len(nets), 2),
        "trades_mean": round(st.mean(r["trades"] for r in rows), 1),
        "trades_total": len(allp),
        "win_rate_pooled": round(len(w) / len(allp), 3) if allp else None,
        "avg_win_pooled": round(st.mean(w), 2) if w else None,
        "avg_loss_pooled": round(st.mean(l), 2) if l else None,
        "pnl_per_trade": round(st.mean(allp), 2) if allp else None,
        "max_dd_mean": round(st.mean(r["max_dd_eur"] for r in rows), 2),
        "max_dd_worst": max(r["max_dd_eur"] for r in rows),
        "fees_mean": round(st.mean(r["fees_eur"] for r in rows), 2),
        "gross_mean": round(st.mean(r["gross_before_fees"] for r in rows), 2),
    }
    (out / "summary.json").write_text(json.dumps({"summary": summary, "runs": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("SUMMARY", json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
