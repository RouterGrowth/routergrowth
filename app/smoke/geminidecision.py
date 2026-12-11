"""python -m app.smoke.geminidecision  (needs GEMINI_API_KEY on the paid project; well under $0.01)"""
from ..adapters.geminidecision import VERIFIED, GeminiDecisionAdapter
from ._runner import main_for

QUESTIONS = {
    "b2b_seller": {"type": "noul", "instructions": "Does the company in <row> sell software to other businesses?",
                   "criteria": {"true": "it sells software to businesses", "false": "it sells to consumers, or not software"}},
    "role": {"type": "choice", "instructions": "What is the person's role in <row>?",
             "criteria": {"founder": "founded or runs the company", "sales": "sells or leads sales", "engineer": "builds the product", "other": ""}},
    "seniority": {"type": "score", "instructions": "How senior is the person in <row>?",
                  "criteria": ["individual contributor", "manager or lead", "executive or founder"]},
}
PAYLOADS = {
    "ai.decide": {"input": "<row>Jane Doe, CEO and co-founder at Acme, a payroll API for HR platforms.</row>", "questions": QUESTIONS},
    "ai.decide:image": {"input": "Judge the attached video cover frame.",
                        "media": [{"type": "image", "url": "https://example.com/creator.jpg"}],
                        "questions": {"person_on_screen": {"type": "noul", "instructions": "Does a person appear in the image?"},
                                      "format": {"type": "choice", "instructions": "What kind of video does this cover belong to?",
                                                 "criteria": {"product_demo": "", "talking_head": "", "lifestyle": "", "other": ""}}}},
}
if __name__ == "__main__":
    raise SystemExit(main_for("gemini", GeminiDecisionAdapter, PAYLOADS, lambda s: bool(s.gemini_api_key), VERIFIED))
