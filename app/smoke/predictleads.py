"""python -m app.smoke.predictleads  (needs PREDICTLEADS_API_KEY + PREDICTLEADS_API_TOKEN)"""
from ..adapters.predictleads import VERIFIED, PredictLeadsAdapter
from ._runner import main_for

PAYLOADS = {
    "company.signals": {"domain": "openrouter.ai"},
    "company.jobs": {"domain": "openrouter.ai", "limit": 5},
    "company.funding": {"domain": "openrouter.ai"},
    "company.technologies": {"domain": "openrouter.ai"},
}
if __name__ == "__main__":
    raise SystemExit(main_for("predictleads", PredictLeadsAdapter, PAYLOADS,
                              lambda s: bool(s.predictleads_api_key and s.predictleads_api_token), VERIFIED))
