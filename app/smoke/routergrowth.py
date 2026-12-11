"""python -m app.smoke.routergrowth  (first-party DNS checks; free)"""
from ..adapters.routergrowth import VERIFIED, RouterGrowthAdapter
from ._runner import main_for

PAYLOADS = {"email.domain_health": {"domain": "routergrowth.com"}}
if __name__ == "__main__":
    raise SystemExit(main_for("routergrowth", RouterGrowthAdapter, PAYLOADS, lambda s: True, VERIFIED))
