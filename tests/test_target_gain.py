import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from check_regression import write_scenario


@pytest.mark.parametrize(("fee", "spread", "expected"), [
    ("3.80", "0.6", [
        # Lot risque : perte au stop frais compris sous 0,5 % (646 unités) ; à l'objectif, le trade perdrait
        # 2 EUR net : refusé par le filtre « objectif net de frais », aussi en backtest.
        "EUR/USD BUY | Si l'objectif est atteint | montant indéterminé (objectif net de frais insuffisant : gain net -2.00 EUR < 1.2 x perte nette 5.00 EUR)",
        "EUR/USD SELL | Si l'objectif est atteint | montant indéterminé (objectif net de frais insuffisant : gain net -2.00 EUR < 1.2 x perte nette 5.00 EUR)",
    ]),
    ("0", "0.6", ["2693 unités, entrée 1.07750, objectif 1.08050 | brut +7.48 EUR | frais aller-retour 0.00 EUR | net +7.48 EUR"]),
    ("10", "0.6", ["EUR/USD BUY | Si l'objectif est atteint | montant indéterminé (frais aller-retour (10.00 EUR) ≥ budget de risque (5.00 EUR))"]),
    ("3.80", "8", ["EUR/USD BUY | Si l'objectif est atteint | montant indéterminé (spread 8.0 pips trop large)",
                   "EUR/USD SELL | Si l'objectif est atteint | montant indéterminé (spread 8.0 pips trop large)"]),
])
def test_visible_target_gain(tmp_path, fee, spread, expected):
    write_scenario(tmp_path)
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(ROOT / "backtest.py"), "--config", "scenario.yaml",
         "--csv", "bars.csv", "--seed", "1", "--bar-minutes", "1", "--spread", spread,
         "--fee", fee, "--db", "replay.sqlite"],
        cwd=tmp_path, check=True, capture_output=True, encoding="utf-8",
    )
    for fragment in expected:
        assert fragment in result.stdout
