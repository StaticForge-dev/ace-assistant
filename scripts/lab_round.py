"""One setup-lab round exactly like Noah's „Such neue Setups“, run from a dev session while Ace runs.

Ace's own database (the round is claimed there atomically: the 1-per-day lock holds and the running Ace cannot
start a second one), the Claude subscription via the real router (providers.yaml), the candle cache. Prints
only the lab's own note and the new rules' learning numbers. Run: ``uv run python -P scripts/lab_round.py``.
"""

import json
import sys
import time
from pathlib import Path

from ace_core.playbook import load_playbook_config
from ace_core.setup_lab import SYSTEM, SetupLab
from ace_core.trading import load_trading_config
from ace_desktop.brain_keeper import Researcher
from ace_kernel.config import load_models, load_providers
from ace_kernel.db import Database
from ace_kernel.router import Router

root = Path(__file__).resolve().parents[1]
config = root / "config" / "trading.yaml"
router = Router(
    load_providers(root / "config" / "providers.yaml"),
    load_models(root / "config" / "models.yaml"),
    "desktop",
)
researcher = Researcher(router=router)
db = Database(root / "data" / "desktop.db")
lab = SetupLab(
    db,
    cfg=lambda: load_playbook_config(config),
    trading=lambda: load_trading_config(config),
    ask=lambda text, go: researcher.ask(text, go, SYSTEM, "", "sensitive"),
    cache=root / "data" / "cache" / "candles",
)
before = {r["id"] for r in db.query("SELECT id FROM setup_lab_rules")}
t = time.monotonic()
result = lab.run(lambda: True)
print(f"took {time.monotonic() - t:.0f}s, result: {result}")  # [] = locked (last round < 1 day ago)
for row in db.query(
    "SELECT id, name, rule, state, learn, note FROM setup_lab_rules ORDER BY created_at DESC LIMIT 8"
):
    if row["id"] in before:
        continue
    rule = json.loads(row["rule"])
    learn = json.loads(row["learn"])
    print(f"- {row['name']} [{rule.get('tf', '1h')}] state={row['state']} note={row['note']!r}")
    print(f"    conditions={rule['conditions']} stop_atr={rule['stop_atr']} rr={rule['rr']}")
    trades, pf, exp = learn.get("trades"), learn.get("profit_factor"), learn.get("expectancy_r")
    print(f"    learn: trades={trades} pf={pf} exp={exp}")
print("looks used:", lab.tests_so_far())
sys.stdout.flush()
