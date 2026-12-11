"""python -m app.smoke.tinyfish  (needs TINYFISH_API_KEY; at most $0.16: one run
capped at 10 steps on a static page)"""
from ..adapters.tinyfish import VERIFIED, TinyFishAdapter
from ._runner import main_for

PAYLOADS = {"web.agent": {"url": "https://www.routergrowth.com/",
                          "goal": "List every monthly plan with its name and price.", "max_steps": 10}}
if __name__ == "__main__":
    raise SystemExit(main_for("tinyfish", TinyFishAdapter, PAYLOADS, lambda s: bool(s.tinyfish_api_key), VERIFIED))
