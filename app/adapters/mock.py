"""Mock provider adapter (brief §19.5): implement mocks and fixtures first."""

import hashlib
import re
import time

from ..catalog import CAPABILITIES
from ..errors import err
from .base import Outcome, Quote, RawProviderResponse, Secret

SIMULATED_NOTE = "Simulated example data from the RouterGrowth mock provider. Not real provider output."


def _seed(payload: dict) -> int:
    return int(hashlib.sha256(repr(sorted(payload.items())).encode()).hexdigest()[:8], 16)


class MockAdapter:
    """Stands in for any catalog provider while live adapters are gated off."""

    def __init__(self, provider_slug: str, price_micro: int):
        self.provider_slug = provider_slug
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return [c for c, cap in CAPABILITIES.items() if cap["status"] == "live"]

    def validate_input(self, capability: str, payload: dict) -> dict:
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request",
                      f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        unknown = [k for k in payload if k not in schema.get("properties", {})]
        if unknown:
            raise err("invalid_request", f"Unknown input field(s): {', '.join(unknown)}.")
        if capability == "email.send" and payload.get("attachments") not in (None, []):
            from .. import attachments
            payload = {**payload, "attachments": attachments.validate(payload["attachments"])}
        if capability == "email.inbox" and not (payload.get("inbox_id") and payload.get("display_name")):
            missing = [f for f in ("name", "domain") if not payload.get(f)]
            if missing:
                raise err("invalid_request", f"Missing required input field(s): {', '.join(missing)}. "
                                             "Create an inbox with name + domain, or rename one with inbox_id + display_name.",
                          {"required": ["name", "domain"]})
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=self.price_micro)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        text = " ".join(str(v) for v in payload.values()).lower()
        generic = re.sub(r"(?:nomatch|fail|timeout):[a-z0-9_-]+", "", text)
        if f"timeout:{self.provider_slug}" in text or "timeout" in generic:
            body = {"mock_outcome": "timeout"}
        elif f"fail:{self.provider_slug}" in text or "fail" in generic:
            body = {"mock_outcome": "error", "message": "simulated upstream failure"}
        elif f"nomatch:{self.provider_slug}" in text or "nomatch" in generic:
            body = {"mock_outcome": "no_match"}
        else:
            body = {"mock_outcome": "ok", "data": self._fabricate(capability, payload)}
        duration = int((time.monotonic() - started) * 1000) + 40
        return RawProviderResponse(status_code=200, payload=body, duration_ms=duration)

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        outcome = response.payload.get("mock_outcome")
        billing = CAPABILITIES[capability]["billing"]
        if outcome == "ok":
            return Outcome("succeeded", billable=True)
        if outcome == "no_match":
            return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                           detail="no result matched the input")
        if outcome == "timeout":
            return Outcome("provider_timeout", billable=False, detail="simulated timeout")
        return Outcome("provider_error", billable=False,
                       detail=response.payload.get("message", "provider error"))

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        return 0, "simulated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        data = response.payload.get("data", {})
        return {**data, "simulated": True, "note": SIMULATED_NOTE}

    def _fabricate(self, capability: str, p: dict) -> dict:
        s = _seed(p)
        domain = p.get("company_domain") or p.get("domain") or "example.com"
        if capability == "contact.find":
            email = f"{p['first_name']}.{p['last_name']}@{domain}".lower().replace(" ", "")
            return {"email": email, "status": "verified", "confidence": round(0.85 + (s % 12) / 100, 2),
                    "person": {"first_name": p["first_name"], "last_name": p["last_name"]},
                    "company": {"domain": domain}}
        if capability == "contact.decision_maker":
            role = str(p.get("role") or "ceo")
            return {"email": f"alex.rivera@{domain}".lower(), "status": "valid", "role": role,
                    "person": {"first_name": "Alex", "last_name": "Rivera", "full_name": "Alex Rivera",
                               "position": "CEO" if role == "ceo" else f"Head of {role.title()}", "linkedin_url": ""},
                    "company": {"domain": domain, "name": ""}, "mx_provider": ""}
        if capability == "contact.verify":
            return {"email": p["email"], "status": "deliverable", "confidence": round(0.9 + (s % 9) / 100, 2)}
        if capability == "company.enrich":
            return {"company": {"domain": domain, "name": domain.split(".")[0].title()},
                    "industry": "Software", "employee_range": f"{10 * (1 + s % 20)}-{10 * (2 + s % 20)}",
                    "location": {"country": "US"}}
        if capability == "company.signals":
            return {"company": {"domain": domain},
                    "signals": [{"type": "hiring", "title": "Opened 3 sales roles", "observed_days_ago": s % 30},
                                {"type": "funding", "title": "Announced a funding round", "observed_days_ago": s % 90}]}
        if capability == "company.technologies":
            return {"company": {"domain": domain},
                    "technologies": [{"name": "Segment", "category": "analytics"},
                                     {"name": "HubSpot", "category": "crm"}]}
        if capability == "technology.products":
            name = str(p.get("query") or p.get("category") or "Simulated CRM")
            return {"tracked": True, "total": 1, "closest": [],
                    "products": [{"name": name, "display_name": name, "category": p.get("category") or "CRM", "group": "Sales & Revenue",
                                  "market": "Mid-Market", "website": "simulated-crm.example.com", "detected_from": "dns record",
                                  "stops_tracked": True, "data_since": "2025-01-01", "companies": 1200}]}
        if capability in ("technology.changes", "technology.customers"):
            vendor = {"name": p.get("vendor") or "Simulated CRM", "url": "simulated-crm.example.com", "category": p.get("category") or "CRM"}
            rows = [{"id": str(s + i), "company": {"name": f"Simulated Company {i + 1}", "domain": f"simulated-{i + 1}.example.com", "linkedin_url": "",
                                                    "industry": "Software Development", "size": "51-200", "country": "US", "description": "A simulated company."},
                     "vendor": vendor, "plan": "", "source_url": ""} for i in range(min(int(p.get("limit") or 3), 3))]
            page = {"total": len(rows), "next_cursor": "", "has_more": False}
            if capability == "technology.customers":
                return {"customers": [{**r, "first_seen": "2026-01-15"} for r in rows], **page}
            return {"changes": [{**r, "change": "stopped", "change_type": "stop_usage", "detected_at": "2026-10-15T12:00:00+00:00", "detected_from": "dns record",
                                 "description": f"{r['company']['name']} stopped using {vendor['name']}"} for r in rows], **page}
        if capability == "seo.serp":
            return {"keyword": p["keyword"],
                    "results": [{"position": i + 1, "url": f"https://result-{i + 1}.example.com",
                                 "title": f"Result {i + 1} for {p['keyword']}"} for i in range(5)]}
        if capability == "seo.keywords":
            return {"keyword": p["keyword"], "volume": 1000 + s % 9000,
                    "ideas": [{"keyword": f"{p['keyword']} {sfx}", "volume": 100 + (s + i) % 900}
                              for i, sfx in enumerate(["pricing", "alternatives", "api"])]}
        if capability == "seo.backlinks":
            return {"domain": domain, "referring_domains": 50 + s % 500,
                    "backlinks": [{"source": f"https://blog-{i}.example.com/post", "anchor": domain}
                                  for i in range(3)]}
        if capability == "social.profile":
            return {"platform": p["platform"], "handle": p["handle"],
                    "profile": {"name": f"Simulated {p['handle'].lstrip('@')}", "handle": p["handle"].lstrip("@"),
                                "followers": 1000 + s % 90000, "bio": "Simulated profile bio.",
                                "website": f"https://{p['handle'].lstrip('@').lower()}.example.com",
                                "domain": f"{p['handle'].lstrip('@').lower()}.example.com",
                                "links": [f"https://{p['handle'].lstrip('@').lower()}.example.com"],
                                "profile_url": f"https://www.{p['platform']}.com/{p['handle'].lstrip('@')}"}}
        if capability == "social.posts":
            return {"platform": p["platform"], "handle": p["handle"],
                    "posts": [{"id": f"post_{s % 1000 + i}", "text": "Simulated post content.",
                               "likes": (s + i) % 500} for i in range(3)]}
        if capability == "web.search":
            from .. import search_filters
            f = search_filters.parse(capability, p)
            if f and f.domains:
                return {"query": p["query"],
                        "results": [{"position": i + 1, "url": f"https://{f.domains[0]}/source-{i + 1}",
                                     "title": f"Source {i + 1} for {f.query}", "snippet": "Simulated search snippet."}
                                    for i in range(min(int(p.get("limit") or 5), 10))]}
            return {"query": p["query"],
                    "results": [{"position": i + 1, "url": f"https://source-{i + 1}.example.com",
                                 "title": f"Source {i + 1} for {p['query']}",
                                 "snippet": "Simulated search snippet."}
                                for i in range(min(int(p.get("limit") or 5), 10))]}
        if capability == "web.extract":
            return {"url": p["url"], "title": "Simulated leadership page", "template": p.get("template") or "custom",
                    "page_date": "2026-09-01", "organization": "Simulated Command",
                    "records": [{"name": f"Simulated Official {i + 1}", "title": t, "organization": "Simulated Command",
                                 "unit": "PMW 000", "status": "current", "as_of_date": "2026-09-01",
                                 "evidence_text": f"{t}: Simulated Official {i + 1}", "source_url": p["url"], "source_date": "2026-09-01"}
                                for i, t in enumerate(("Program Manager", "Deputy Program Manager", "Technical Director"))],
                    "markdown": "# Simulated leadership page"}
        if capability == "web.scrape":
            return {"url": p["url"], "title": "Simulated page title",
                    "markdown": f"# Simulated page\n\nScraped from {p['url']}."}
        if capability == "ads.search":
            return {"query": p["query"],
                    "ads": [{"advertiser": p["query"], "platform": p.get("platform", "meta"),
                             "headline": "Simulated ad creative", "first_seen_days_ago": (s + i) % 60}
                            for i in range(2)]}
        if capability == "seo.domain_overview":
            return {"domain": domain, "organic": {"keywords": 100 + s % 5000, "traffic": 500 + s % 20000,
                                                  "top_3": s % 40, "top_10": s % 200},
                    "paid": {"keywords": s % 50, "traffic": s % 900}}
        if capability == "seo.ranked_keywords":
            return {"domain": domain, "total": 100 + s % 5000,
                    "keywords": [{"keyword": f"{domain.split('.')[0]} {sfx}", "position": i + 1,
                                  "volume": 100 + (s + i) % 900} for i, sfx in enumerate(["pricing", "login", "api"])]}
        if capability == "seo.competitors":
            return {"domain": domain, "competitors": [{"domain": f"competitor-{i + 1}.example.com",
                                                       "shared_keywords": 10 + (s + i) % 90,
                                                       "avg_position": 3 + i} for i in range(3)]}
        if capability == "seo.page_audit":
            return {"url": p["url"], "status_code": 200, "score": 70 + s % 30, "title": "Simulated page title",
                    "h1": ["Simulated H1"], "links": {"internal": 12, "external": 3},
                    "issues": ["low_content_rate"] if s % 2 else []}
        if capability == "aeo.answer":
            return {"prompt": p["prompt"], "model": f"simulated-{p.get('assistant') or 'chatgpt'}",
                    "answer": "Simulated assistant answer citing two sources.",
                    "sources": [{"url": "https://source-1.example.com", "title": "Source 1"},
                                {"url": "https://source-2.example.com", "title": "Source 2"}],
                    "source_domains": ["source-1.example.com", "source-2.example.com"]}
        if capability == "local.places":
            return {"query": p["query"], "places": [{"name": f"Simulated place {i + 1}", "rating": 4.0 + (s + i) % 10 / 10,
                                                     "reviews_count": 10 + (s + i) % 300, "address": "1 Example St"}
                                                    for i in range(3)]}
        if capability == "news.search":
            return {"query": p["query"], "articles": [{"title": f"Simulated headline {i + 1} about {p['query']}",
                                                       "url": f"https://news-{i + 1}.example.com", "source": "Example News"}
                                                      for i in range(3)]}
        if capability == "social.search":
            return {"posts": [{"id": f"post_{s % 1000 + i}", "text": f"Simulated post mentioning {p['query']}.",
                               "author": "someone", "engagement": {"likes": (s + i) % 500}} for i in range(3)]}
        if capability == "social.comments":
            return {"comments": [{"id": f"c_{s % 1000 + i}", "text": "Simulated comment.", "author": "someone",
                                  "likes": (s + i) % 50} for i in range(3)]}
        if capability == "social.post":
            return {"platform": p.get("platform") or "x",
                    "post": {"id": f"post_{s % 1000}", "url": p["url"], "text": "Simulated post content.",
                             "author": "someone", "author_handle": "someone", "created_at": "2026-09-01T12:00:00Z",
                             "engagement": {"likes": s % 500, "replies": s % 40, "reposts": s % 20, "views": s % 9000}}}
        if capability in ("social.profile_search", "social.followers"):
            n = min(int(p.get("limit") or 3), 3)
            return {"profiles": [{"platform": p["platform"], "name": f"Simulated Account {i + 1}",
                                  "handle": f"simulated_{s % 1000 + i}", "followers": 100 + (s + i) % 9000,
                                  "bio": "Simulated bio.",
                                  "profile_url": f"https://www.{p['platform']}.com/simulated_{s % 1000 + i}"}
                                 for i in range(n)]}
        if capability == "social.transcript":
            return {"platform": p.get("platform") or "youtube", "url": p["url"], "language": "en", "source": "captions",
                    "text": "Simulated transcript of the video.",
                    "segments": [{"start": 0.0, "end": 2.5, "text": "Simulated transcript"},
                                 {"start": 2.5, "end": 4.0, "text": "of the video."}]}
        if capability == "social.contact":
            h = str(p["handle"]).lstrip("@").lower()
            return {"platform": p["platform"], "contact": {"handle": h, "email": f"hello@{h}.example.com",
                                                           "emails": [f"hello@{h}.example.com"],
                                                           "website": f"https://{h}.example.com"}}
        if capability == "local.place":
            out = {"place": {"name": "Simulated place", "category": "Cafe", "address": "1 Example St",
                             "phone": "+1 555 0100", "website": "https://place.example.com", "domain": "place.example.com",
                             "rating": 4.5, "reviews_count": 10 + s % 300, "place_id": str(p["place"]),
                             "opening_hours": [{"day": "Monday", "hours": "8 AM to 6 PM"}]}}
            if p.get("contacts"):
                out["contacts"] = {"email": "hello@place.example.com", "emails": ["hello@place.example.com"],
                                   "socials": {"instagram": ["https://www.instagram.com/simulated_place/"]}}
            return out
        if capability == "people.search":
            return {"people": [{"name": f"Simulated Person {i + 1}", "headline": "Head of Sales", "location": "Lyon, France",
                                "current_title": "Head of Sales", "current_company": f"Company {i + 1}",
                                "linkedin_url": f"https://www.linkedin.com/in/simulated-{i + 1}"} for i in range(3)]}
        if capability == "company.jobs":
            return {"jobs": [{"title": f"Simulated role {i + 1}", "company": p.get("company") or domain, "location": "Remote",
                              "posted_at": "2026-09-01", "url": f"https://jobs.example.com/{i + 1}"} for i in range(3)]}
        if capability == "company.funding":
            return {"company": {"name": domain.split(".")[0].title()}, "total_funding": 12_000_000,
                    "latest_round": {"type": "Series A", "amount": 10_000_000, "date": "2026-03-01"},
                    "funding_rounds": [{"type": "Seed", "amount": 2_000_000, "date": "2025-01-01", "investors": ["Simulated Ventures"]}],
                    "investors": ["Simulated Ventures"]}
        if capability == "funding.rounds":
            stages = p.get("stages") or ["seed", "series_a"]
            rounds = [{"id": f"simulated-{i + 1}.example.com:{stages[i % len(stages)]}",
                       "company": {"name": f"Simulated Startup {i + 1}", "domain": f"simulated-{i + 1}.example.com",
                                   "website": f"https://simulated-{i + 1}.example.com", "linkedin_url": "",
                                   "country": "US", "hq": "San Francisco, United States", "sector": "ai",
                                   "description": "A simulated company."},
                       "stage": stages[i % len(stages)], "stage_as_written": stages[i % len(stages)].replace("_", " ").title(),
                       "amount_usd": 5_000_000 * (i + 1), "amount": {"value": 5 * (i + 1), "currency": "USD", "as_written": f"${5 * (i + 1)}M"},
                       "announced_on": "2026-10-15", "lead_investors": ["Simulated Ventures"], "investors": ["Example Capital"],
                       "certainty": "announced", "verified": True, "confidence": 0.9,
                       "sources": [{"url": f"https://news.example.com/simulated-{i + 1}", "host": "news.example.com",
                                    "title": "Simulated raises a round", "published": "2026-10-15"}],
                       "confirmed_by": ["fireround", "signalbase"] if i == 0 else ["fireround"]} for i in range(3)]
            return {"rounds": rounds, "counts": {"rounds": 3, "fireround": 3, "signalbase_only": 0, "confirmed_by_both": 1}}
        if capability == "funding.companies":
            rows = [{"id": f"00000000-0000-0000-0000-00000000000{i + 1}", "name": f"Simulated Startup {i + 1}", "domain": f"simulated-{i + 1}.example.com",
                     "linkedin_url": "", "crunchbase_url": "", "twitter_url": "", "description": "A simulated company.", "size": "11-50",
                     "founded_on": "2023-01-01", "status": "active", "ipo_status": "private", "acquired": False, "country": "United States",
                     "state": "California", "city": "San Francisco", "region": "San Francisco Bay Area", "industries": ["FinTech"],
                     "total_raised_usd": 0, "rounds_count": 2, "investors_count": 3, "valuation_usd": None, "valuation_on": "", "relevance": None,
                     "latest_round": {"id": f"10000000-0000-0000-0000-00000000000{i + 1}", "stage": "series_a", "round_type": "SERIES_A", "extension": False,
                                      "amount_usd": 0, "announced_on": "2026-10-15", "description": "A simulated round.", "investor_ids": [],
                                      "angel_investor_ids": [], "sources": [{"url": f"https://news.example.com/simulated-{i + 1}", "published": "2026-10-15", "primary": True}]}}
                    for i in range(min(int(p.get("limit") or 3), 3))]
            return {"companies": rows, "total": len(rows), "next_cursor": "", "has_more": False, "filters": []}
        if capability in ("funding.people", "investor.people"):
            investor = capability == "investor.people"
            rows = [{"id": f"20000000-0000-0000-0000-00000000000{i + 1}", "name": f"Simulated Person{i + 1}", "title": "Partner" if investor else "CEO",
                     "linkedin_url": f"https://www.linkedin.com/in/simulated-{i + 1}", "twitter_url": "", "crunchbase_url": "", "location": "San Francisco, CA",
                     "country": "US", "about": "", "is_founder": not investor, "company": {"id": "", "name": f"Simulated {i + 1}", "domain": f"simulated-{i + 1}.example.com"},
                     "is_investor": investor, "is_angel": False, "has_led_a_round": investor, "firms": [], "deals": 12 if investor else None, "deals_led": 3 if investor else None,
                     "deals_last_12_months": 4 if investor else None, "last_deal_on": "2026-09-01" if investor else "", "top_industries": ["FinTech"] if investor else [],
                     "matching_deals": None, "matching_leads": None} for i in range(min(int(p.get("limit") or 3), 3))]
            return {"people": rows, "total": len(rows), "next_cursor": "", "has_more": False, "filters": []}
        if capability == "funding.round_investors":
            return {"investors": [{"id": "30000000-0000-0000-0000-000000000001", "name": "Simulated Ventures", "lead": True, "round_type": "SERIES_A", "domain": "simulated-ventures.example.com",
                                   "linkedin_url": "", "crunchbase_url": "", "partners": [{"id": "", "name": "Simulated Partner", "linkedin_url": "", "twitter_url": "", "crunchbase_url": ""}]}],
                    "angels": []}
        if capability in ("investor.search", "investor.profile"):
            row = {"id": "30000000-0000-0000-0000-000000000001", "name": "Simulated Ventures", "domain": p.get("domain") or "simulated-ventures.example.com", "website": "",
                   "linkedin_url": "", "crunchbase_url": "", "description": "A simulated firm.", "size": "11-50", "stage_focus": "Series A", "contact_email": "", "contact_phone": "",
                   "country": "United States", "state": "California", "city": "San Francisco", "deals": 40, "deals_led": 12, "deals_last_12_months": 8, "deals_led_last_12_months": 3,
                   "last_deal_on": "2026-09-01", "top_industries": ["FinTech"], "top_locations": ["San Francisco"], "top_stages": ["SERIES_A"], "matching_deals": None, "matching_leads": None}
            if capability == "investor.profile":
                return {"investor": row}
            return {"investors": [row], "total": 1, "next_cursor": "", "has_more": False, "filters": []}
        if capability == "email.domain_health":
            return {"domain": domain, "score": 84, "mx": [{"priority": 10, "host": "mx.example.com"}],
                    "spf": {"present": True}, "dmarc": {"present": True, "policy": "none"},
                    "dkim": {"selectors_found": ["google"]}, "issues": [], "warnings": ["dmarc_none"]}
        if capability == "email.dmarc_monitor":
            addr = f"rsimulated{s % 1000:03d}@dmarc.example.com"
            record = f"v=DMARC1; p=none; rua=mailto:{addr}"
            return {"domain": domain, "status": "pending_dns", "report_address": addr, "created": True,
                    "dmarc_record": {"present": False, "record": "", "policy": "", "rua": [], "includes_report_address": False},
                    "dns_record": {"type": "TXT", "name": f"_dmarc.{domain}", "value": record},
                    "reports_received": 0, "last_report_at": "", "started_at": "2026-10-20T09:00:00Z",
                    "next_step": "Publish dns_record at the domain's DNS provider, then run this again to confirm."}
        if capability == "email.dmarc_report":
            sources = [{"source_ip": "203.0.113.10", "reverse_dns": "mail-simulated.google.com", "sender": "Google",
                        "messages": 940, "dmarc_pass": 940, "dmarc_fail": 0, "dkim_pass": 940, "spf_pass": 930,
                        "header_from": [domain], "dispositions": {"none": 940}, "dkim_domains": [domain], "spf_domains": [domain]},
                       {"source_ip": "198.51.100.7", "reverse_dns": "", "sender": "", "messages": 60, "dmarc_pass": 0,
                        "dmarc_fail": 60, "dkim_pass": 0, "spf_pass": 0, "header_from": [domain], "dispositions": {"none": 60},
                        "dkim_domains": [], "spf_domains": ["unknown.example"]}]
            return {"domain": domain, "status": "receiving", "days": p.get("days") or 7,
                    "period": {"from": "2026-10-13T00:00:00Z", "to": "2026-10-20T00:00:00Z"}, "reports": 14,
                    "messages": 1000, "dmarc_pass": 940, "dmarc_fail": 60, "pass_rate": 0.94, "policy": {"p": "none"},
                    "by_reporter": [{"reporter": "google.com", "reports": 7, "messages": 800, "dmarc_pass": 760, "pass_rate": 0.95},
                                    {"reporter": "Outlook.com", "reports": 7, "messages": 200, "dmarc_pass": 180, "pass_rate": 0.9}],
                    "sources": sources, "failing_sources": sources[1:], "daily": [],
                    "readiness": {"verdict": "monitoring", "advice": "p=none only observes. Get passing mail to 98% before p=quarantine."},
                    "next_step": "Fix or identify 198.51.100.7, then move to p=quarantine."}
        if capability == "domain.search":
            name = (p.get("name") or "acme").split(".")[0]
            return {"results": [{"domain": f"{name}.{t}", "available": i % 2 == 0, "premium": False,
                                 "price": 14.9 + i if i % 2 == 0 else None} for i, t in enumerate(["com", "io", "co"])]}
        if capability == "domain.register":
            return {"domain": p["domain"], "order": 1000 + s % 1000, "paid": 16.99, "expires_at": "2027-09-02",
                    "nameservers": ["ns1.simulated.example", "ns2.simulated.example"],
                    "next_step": "Attach it for sending with email.domain, then write the records with domain.dns."}
        if capability == "domain.dns":
            return {"domain": p["domain"], "created": [{"id": 1, **{k: r.get(k) for k in ("type", "host", "answer")}} for r in p.get("records") or []], "failed": []}
        if capability == "email.domain":
            return {"domain_id": "dom_simulated", "domain": p["domain"], "status": "PENDING", "created": True,
                    "records": [{"type": "TXT", "name": f"_agentmail.{p['domain']}", "value": "simulated", "status": "MISSING"}],
                    "setup_url": "", "next_step": "Simulated: add the records, then run again."}
        if capability == "email.inbox":
            if p.get("inbox_id") and not p.get("name"):
                return {"inbox_id": p["inbox_id"], "address": p["inbox_id"], "display_name": p.get("display_name") or "",
                        "created": False, "renamed": True}
            address = f"{p.get('name') or 'main'}@{p.get('domain') or 'simulated.example'}"
            return {"inbox_id": address, "address": address, "display_name": p.get("display_name") or "", "created": True, "renamed": False}
        if capability == "email.inboxes":
            return {"inboxes": [{"inbox_id": "alex@simulated.example", "address": "alex@simulated.example",
                                 "domain": "simulated.example", "display_name": "Alex (simulated)"}],
                    "domains": [{"domain": "simulated.example", "domain_id": "dom_simulated", "status": "VERIFIED", "verified": True}],
                    "count": 1, "next_step": "Simulated: send from an inbox with email.send, read replies with email.messages."}
        if capability == "email.send":
            return {"message_id": f"msg_{s % 100000}", "thread_id": f"thr_{s % 1000}"}
        if capability == "email.messages":
            if p.get("message_id"):
                return {"messages": [{"message_id": str(p["message_id"]), "thread_id": "thr_1", "from": "reply@example.com",
                                      "subject": "Re: hello", "preview": "Simulated reply.", "labels": ["received"],
                                      "text": "Simulated reply.", "text_from_html": False, "links": [], "html": False}],
                        "count": 1}
            return {"messages": [{"message_id": f"msg_{s % 100000 + i}", "thread_id": "thr_1", "from": "reply@example.com",
                                  "subject": "Re: hello", "preview": "Simulated reply.", "labels": ["received"], "warmup": False} for i in range(2)],
                    "count": 2}
        if capability == "avatar.video":
            return {"video_id": f"sim{s:08x}", "name": p.get("name"), "status": "queued",
                    "hosted_url": "https://videos.simulated.example/sim", "created_at": "",
                    "next_step": "Simulated: no video was rendered."}
        if capability == "avatar.video_status":
            return {"videos": [{"video_id": p.get("video_id") or f"sim{s:08x}", "status": "ready",
                                "hosted_url": "https://videos.simulated.example/sim", "download_url": None}],
                    "count": 1, "total": 1, "next_step": "Simulated video."}
        if capability == "avatar.replicas":
            return {"replicas": [{"replica_id": "rsim0001", "name": "Simulated stock replica", "type": "stock",
                                  "status": "completed"}],
                    "count": 1, "own": 0, "stock_total": 1, "next_step": "Simulated replicas."}
        if capability == "avatar.replica_train":
            return {"replica_id": f"rsim{s:08x}", "status": "started", "next_step": "Simulated: nothing was trained."}
        if capability == "email.warmup":
            action = p.get("action") or "start"
            if action == "connect":
                return {"inbox_id": p.get("inbox_id") or "", "action": "connect", "status": "connecting",
                        "connect_url": "https://app.mailivery.io/embed/form?simulated=1", "expires_in": 900,
                        "emails_per_day": None, "ramp_up": "", "timezone": "", "filter_id": "", "charged_through": "",
                        "next_step": "Simulated: no connect link was issued and no mailbox was connected."}
            status = {"pause": "paused", "stop": "stopped"}.get(action, "active")
            return {"inbox_id": p.get("inbox_id") or "", "action": "create" if action == "start" else action, "status": status,
                    "emails_per_day": p.get("emails_per_day") or 20, "ramp_up": p.get("ramp_up") or "slow",
                    "timezone": p.get("timezone") or "", "filter_id": "#SIM", "charged_through": "",
                    "next_step": "Simulated: no inbox joined a warm-up network."}
        if capability == "email.placement_test":
            if (p.get("action") or "create") == "unschedule":
                return {"test_id": p.get("test_id") or "", "action": "unschedule", "status": "stopped",
                        "schedule": {"every": "", "status": "stopped"}, "next_step": "Simulated: no schedule was stopped."}
            seed_list = (p.get("method") or "seed_list") == "seed_list"
            return {"test_id": f"{s % 100000}", "action": "create", "name": p.get("name") or "Simulated test",
                    "method": p.get("method") or "seed_list", "status": "pending_send" if seed_list else "sending", "seeds": 4,
                    "seed_list": [f"seed{i}@seeds.simulated.example" for i in range(1, 5)] if seed_list else [],
                    "tracking_code": "plcmntchckr-simulated" if seed_list else "", "estimated_completion": "",
                    "next_step": "Simulated: no seed mailbox will receive anything."}
        if capability == "email.placement_results":
            return {"tests": [{"test_id": p.get("test_id") or f"{s % 100000}", "name": "Simulated test", "method": "seed_list",
                               "inbox_id": "", "status": "completed", "created_at": "", "completed_at": "",
                               "placement": {"inbox_rate": 0.85, "spam_rate": 0.1, "promotions_rate": 0.05, "blocked_rate": 0.0,
                                             "not_delivered_rate": 0.0, "inbox": 17, "spam": 2, "promotions": 1, "blocked": 0,
                                             "not_delivered": 0},
                               "providers": [{"provider": "gmail_consumer", "total": 5, "inbox": 4, "spam": 1, "promotions": 0,
                                              "inbox_rate": 0.8}],
                               "authentication": {"spf": "pass", "dkim": "pass", "dmarc": "pass"},
                               "recommendations": ["Simulated recommendation."], "emails": [],
                               "next_step": "Simulated placement test."}],
                    "count": 1, "next_step": "Simulated: run a real test with a live key."}
        if capability == "email.blacklist_monitor":
            action = p.get("action") or "add"
            return {"domain": domain, "type": "domain", "action": action,
                    "status": "removed" if action == "remove" else "active", "charged_through": "",
                    "next_step": "Simulated: nothing is monitored."}
        if capability == "email.blacklist_status":
            return {"monitors": [{"domain": domain if p.get("domain") else "simulated.example", "type": "domain",
                                  "status": "active", "detections": 0, "impact": "none", "charged_through": "",
                                  "next_step": "Simulated monitor."}],
                    "count": 1, "next_step": "Simulated: add a real monitor with a live key."}
        if capability == "email.warmup_status":
            return {"warmups": [{"inbox_id": p.get("inbox_id") or "alex@simulated.example", "status": "active",
                                 "provider_status": "active", "emails_per_day": 20, "sent_today": 6, "scheduled_today": 9,
                                 "ramp_up": {"status": "active", "speed": "slow", "day": 5, "days": 60},
                                 "filter_id": "#SIM", "charged_through": "",
                                 "next_step": "Simulated warm-up."}],
                    "count": 1, "next_step": "Simulated: start a real warm-up with a live key."}
        if capability in ("whatsapp.accounts", "gmail.accounts", "outlook.accounts"):
            channel = capability.split(".")[0]
            return {"accounts": [{"name": "simulated", "account_id": channel + "_simulated", "status": "OK",
                                  "connected": True, **({"username": "+14155550123"} if channel == "whatsapp"
                                                        else {"mailbox": "simulated@example.com"})}],
                    "count": 1, "total": 1, "next_step": "Simulated account; no real account is connected."}
        if capability in ("whatsapp.account", "gmail.account", "outlook.account"):
            return {"account_id": "", "name": p.get("name") or "main", "status": "PENDING", "connected": False,
                    "created": False, "accounts": [], "count": 0,
                    "connect_url": "https://account.unipile.com/simulated" if capability.startswith("whatsapp.")
                    else "https://connect.composio.dev/link/simulated",
                    "next_step": "Simulated connection. Use a live key or the dashboard to connect a real account."}
        if capability == "whatsapp.profile":
            return {"provider_id": "14155550123@s.whatsapp.net", "phone": "+14155550123",
                    "name": "Simulated contact", "picture_url": ""}
        if capability == "whatsapp.message":
            return {"chat_id": p.get("chat_id") or "wa_chat_simulated", "message_id": "wa_message_simulated",
                    "provider_id": p.get("provider_id") or "14155550123@s.whatsapp.net"}
        if capability == "whatsapp.messages":
            if p.get("chat_id"):
                return {"chat_id": p["chat_id"], "messages": [{"message_id": "wa_message_simulated", "text": "Simulated reply.",
                                                              "sent_by_me": False}], "cursor": ""}
            return {"chats": [{"chat_id": "wa_chat_simulated", "name": "Simulated contact", "unread_count": 1}], "cursor": ""}
        if capability in ("gmail.send", "outlook.send"):
            channel = capability.split(".")[0]
            return {"account": "simulated", "mailbox": "simulated@example.com", "message_id": channel + "_message_simulated",
                    "thread_id": channel + "_thread_simulated", "in_reply_to": p.get("in_reply_to") or "", "sent": True,
                    "note": "Simulated send; no email was sent."}
        if capability in ("gmail.messages", "outlook.messages"):
            channel = capability.split(".")[0]
            return {"account": "simulated", "mailbox": "simulated@example.com",
                    "messages": [{"message_id": p.get("message_id") or channel + "_message_simulated",
                                  "thread_id": p.get("thread_id") or channel + "_thread_simulated", "subject": "Simulated email",
                                  "text": "Simulated reply.", "html": "<p>Simulated reply.</p>",
                                  "from": {"email": "reply@example.com", "name": "Simulated contact"}}],
                    "count": 1, "cursor": ""}
        if capability == "linkedin.accounts":
            return {"accounts": [{"name": "simulated", "account_id": "acc_simulated", "status": "OK", "connected": True,
                                  "public_identifier": "simulated-person", "profile_url": "https://www.linkedin.com/in/simulated-person",
                                  "username": "simulated@example.com", "connected_at": "2026-09-04T10:00:00Z",
                                  "charged_through": "", "renews_every_days": 30, "unpaid_since": "", "link_expires_at": ""}],
                    "count": 1, "total": 1, "next_step": "Simulated: one connected account, used when account_id is omitted."}
        if capability == "linkedin.account":
            return {"account_id": "acc_simulated", "name": p.get("name") or "main", "status": "PENDING", "connected": False,
                    "created": False, "connect_url": "https://account.unipile.com/simulated", "expires_at": "",
                    "accounts": [], "count": 0, "next_step": "Simulated: open connect_url, sign in, then run again."}
        if capability == "linkedin.search":
            return {"people": [{"provider_id": f"ACoSIM{s % 1000 + i}", "public_identifier": f"simulated-person-{i + 1}",
                                "profile_url": f"https://www.linkedin.com/in/simulated-person-{i + 1}", "name": f"Simulated Person {i + 1}",
                                "headline": f"{p.get('keywords') or 'Growth'} at Example", "location": "Lisbon, Portugal", "degree": 2 + i % 2}
                               for i in range(3)], "cursor": ""}
        if capability == "linkedin.profile":
            return {"provider_id": "ACoSIM1", "public_identifier": "simulated-person", "profile_url": "https://www.linkedin.com/in/simulated-person",
                    "name": "Simulated Person", "headline": "Head of Growth at Example", "location": "Lisbon, Portugal", "degree": 2,
                    "connected": False, "work_experience": [{"company": "Example", "position": "Head of Growth", "current": True}]}
        if capability == "linkedin.invite":
            return {"invitation_id": f"inv_{s % 100000}", "provider_id": p.get("provider_id") or "ACoSIM1"}
        if capability == "linkedin.post":
            pid = f"73{s % 10**17:017d}"
            return {"post_id": pid, "post_url": f"https://www.linkedin.com/feed/update/urn:li:activity:{pid}", "status": "published",
                    "draft_id": "", "as_company": "1234567" if p.get("as_company") else "", "company_name": "Example" if p.get("as_company") else ""}
        if capability in ("searchconsole.accounts", "googleanalytics.accounts"):
            use = "searchconsole.performance" if capability.startswith("searchconsole") else "googleanalytics.report"
            return {"accounts": [{"name": "main", "account_id": "ca_simulated", "status": "OK", "connected": True,
                                  "google_account": "you@example.com", "connected_at": "2026-01-01T00:00:00Z", "connect_url": ""}],
                    "count": 1, "total": 1, "next_step": f"Read it with {use}."}
        if capability in ("searchconsole.account", "googleanalytics.account"):
            use = "searchconsole.performance" if capability.startswith("searchconsole") else "googleanalytics.report"
            return {"name": p.get("name") or "main", "account_id": "ca_simulated", "status": "OK", "connected": True, "connect_url": "",
                    "google_account": "you@example.com", "accounts": [], "count": 1,
                    "next_step": f"Simulated: connected. Read it with {use}."}
        if capability == "searchconsole.sites":
            return {"account": p.get("account_id") or "main", "google_account": "you@example.com", "count": 2,
                    "sites": [{"site": "sc-domain:example.com", "type": "domain", "domain": "example.com", "permission": "owner"},
                              {"site": "https://blog.example.com/", "type": "url_prefix", "domain": "blog.example.com", "permission": "full"}]}
        if capability == "searchconsole.performance":
            dims = [p["dimensions"]] if isinstance(p.get("dimensions"), str) else p.get("dimensions") if isinstance(p.get("dimensions"), list) else ["query"]
            sample = {"query": ["example pricing", "example alternative", "what is example"],
                      "page": ["https://example.com/pricing", "https://example.com/", "https://example.com/blog/guide"],
                      "date": ["2026-01-01", "2026-01-02", "2026-01-03"], "country": ["usa", "gbr", "fra"],
                      "device": ["DESKTOP", "MOBILE", "TABLET"], "search_appearance": ["RICH_RESULT", "VIDEO", "TRANSLATED_RESULT"]}
            rows = [{**{d: sample.get(d, ["", "", ""])[i] for d in dims}, "clicks": 120 - 40 * i, "impressions": 2400 - 600 * i,
                     "ctr": round((120 - 40 * i) / (2400 - 600 * i), 4), "position": round(3.2 + 2.1 * i, 1)}
                    for i in range(3 if dims else 1)]
            return {"account": p.get("account_id") or "main", "site": p.get("site") or "sc-domain:example.com",
                    "start_date": p.get("start_date") or "2026-01-01", "end_date": p.get("end_date") or "2026-01-28",
                    "search_type": p.get("search_type") or "web", "dimensions": dims, "rows": rows, "count": len(rows)}
        if capability == "googleanalytics.properties":
            return {"account": p.get("account_id") or "main", "google_account": "you@example.com", "count": 1,
                    "properties": [{"property": "properties/123456789", "property_id": "123456789", "name": "example.com", "account": "Example"}]}
        if capability == "googleanalytics.report":
            listed = lambda key, default: [p[key]] if isinstance(p.get(key), str) else p[key] if isinstance(p.get(key), list) else default
            metrics, dims = listed("metrics", ["sessions", "users", "views"]), listed("dimensions", ["date"])
            sample = {"date": ["2026-01-01", "2026-01-02", "2026-01-03"], "channel": ["Organic Search", "Direct", "Referral"],
                      "page": ["/", "/pricing", "/blog/guide"], "source": ["google", "(direct)", "linkedin.com"]}
            rows = [{**{d: sample.get(d, ["a", "b", "c"])[i] for d in dims}, **{m: 300 - 90 * i - 20 * j for j, m in enumerate(metrics)}}
                    for i in range(3 if dims else 1)]
            return {"account": p.get("account_id") or "main", "property": "properties/123456789", "property_name": "example.com",
                    "start_date": p.get("start_date") or "2026-01-01", "end_date": p.get("end_date") or "2026-01-28",
                    "metrics": metrics, "dimensions": dims, "rows": rows, "count": len(rows), "total_rows": len(rows),
                    "totals": {m: sum(r[m] for r in rows) for m in metrics}, "timezone": "Europe/Lisbon", "currency": "USD"}
        if capability == "hubspot.accounts":
            return {"accounts": [{"name": "main", "account_id": "ca_simulated", "status": "OK", "connected": True, "portal_id": "1234567",
                                  "hub_domain": "app.hubspot.com", "connected_at": "2026-01-01T00:00:00Z", "connect_url": ""}],
                    "count": 1, "total": 1, "next_step": "Push contacts with hubspot.upsert."}
        if capability == "hubspot.account":
            return {"name": p.get("name") or "main", "account_id": "ca_simulated", "status": "OK", "connected": True, "connect_url": "",
                    "portal_id": "1234567", "hub_domain": "app.hubspot.com", "accounts": [], "count": 1,
                    "next_step": "Simulated: connected. Push contacts with hubspot.upsert."}
        if capability == "hubspot.upsert":
            rows = [c for c in (p.get("contacts") or []) if isinstance(c, dict)]
            contacts = [{"email": str(c.get("email") or ""), "id": str(s % 100000 + i), "created": i % 2 == 0,
                         "url": f"https://app.hubspot.com/contacts/1234567/record/0-1/{s % 100000 + i}"} for i, c in enumerate(rows)]
            created = sum(1 for c in contacts if c["created"])
            return {"account": p.get("account_id") or "main", "portal_id": "1234567", "count": len(contacts), "created": created,
                    "updated": len(contacts) - created, "contacts": contacts, "failed": [], "dropped_properties": [],
                    "ignored_fields": [], "note": ""}
        if capability == "linkedin.invitations_sent":
            return {"account_id": "acc_simulated", "pending": 12, "sent_today": 3, "resets_at": "2026-01-02T00:00:00Z", "last_24h": 3, "last_7d": 12, "undated": 0,
                    "daily_cap": 100, "weekly_cap": 200, "remaining_today": 97, "remaining_this_week": 188, "complete": True,
                    "invitations": [{"name": f"Simulated Person {i + 1}", "provider_id": f"ACoSIM{i}",
                                     "public_identifier": f"simulated-person-{i + 1}",
                                     "profile_url": f"https://www.linkedin.com/in/simulated-person-{i + 1}",
                                     "headline": "Head of Growth at Example", "sent_at": "2026-09-14T09:00:00Z",
                                     "sent_label": "Sent today", "note": "Simulated note."} for i in range(3)],
                    "next_step": "Simulated: send at most 97 invitations now, spaced at random intervals."}
        if capability == "linkedin.message":
            return {"chat_id": f"chat_{s % 1000}", "message_id": f"msg_{s % 100000}"}
        if capability == "linkedin.messages":
            if p.get("chat_id"):
                return {"chat_id": p["chat_id"], "messages": [{"message_id": f"msg_{s % 100000 + i}", "chat_id": p["chat_id"],
                                                               "text": "Simulated reply.", "sent_by_me": i == 0} for i in range(2)]}
            return {"chats": [{"chat_id": f"chat_{s % 1000 + i}", "name": f"Simulated Person {i + 1}", "attendee_provider_id": f"ACoSIM{i}",
                               "unread_count": i, "last_message": "Simulated reply."} for i in range(2)], "cursor": ""}
        if capability == "instagram.accounts":
            return {"accounts": [{"name": "simulated", "account_id": "ig_simulated", "status": "OK", "connected": True,
                                  "public_identifier": "simulated.studio", "profile_url": "https://www.instagram.com/simulated.studio/",
                                  "username": "simulated.studio", "connected_at": "2026-09-13T10:00:00Z",
                                  "charged_through": "", "renews_every_days": 30, "unpaid_since": "", "link_expires_at": ""}],
                    "count": 1, "total": 1, "next_step": "Simulated: one connected account, used when account_id is omitted."}
        if capability == "instagram.account":
            return {"account_id": "ig_simulated", "name": p.get("name") or "main", "status": "PENDING", "connected": False,
                    "created": False, "connect_url": "https://account.unipile.com/simulated", "expires_at": "",
                    "accounts": [], "count": 0, "next_step": "Simulated: open connect_url, sign in, then run again."}
        if capability == "instagram.profile":
            handle = str(p.get("handle") or "simulated.studio").lstrip("@")
            return {"provider_id": f"{s % 10**9}", "messaging_id": f"{s % 10**9}", "handle": handle,
                    "profile_url": f"https://www.instagram.com/{handle}/", "name": f"Simulated {handle}",
                    "bio": "Interior architecture studio. hello@simulated.example.com", "category": "Interior Design Studio",
                    "followers": 1000 + s % 90000, "following": 400, "posts": 120, "verified": False, "private": False,
                    "profile_type": "business", "is_business": True, "following_them": False, "follows_you": False,
                    "website": "https://simulated.example.com", "links": ["https://simulated.example.com"],
                    "domain": "simulated.example.com", "email": "hello@simulated.example.com"}
        if capability == "instagram.message":
            return {"chat_id": p.get("chat_id") or f"igchat_{s % 1000}", "message_id": f"igmsg_{s % 100000}",
                    "messaging_id": p.get("messaging_id") or f"{s % 10**9}", "handle": str(p.get("handle") or "").lstrip("@")}
        if capability == "instagram.messages":
            if p.get("chat_id"):
                return {"chat_id": p["chat_id"], "messages": [{"message_id": f"igmsg_{s % 100000 + i}", "chat_id": p["chat_id"],
                                                               "text": "Simulated reply.", "sent_by_me": i == 0} for i in range(2)]}
            return {"chats": [{"chat_id": f"igchat_{s % 1000 + i}", "name": f"simulated.person{i + 1}", "attendee_provider_id": f"{s % 10**8 + i}",
                               "unread_count": i, "last_message": "Simulated reply."} for i in range(2)], "cursor": ""}
        if capability == "memory.add":
            mode = "facts" if p.get("facts") else "conversation" if p.get("messages") else "text"
            out = {"mode": mode, "document_id": f"doc_sim_{s % 100000}", "status": "done" if mode == "facts" else "queued",
                   "next_step": "Simulated: memory.search and memory.profile would return this within a minute or two."}
            if mode == "facts":
                out["memories"] = [{"id": f"mem_sim_{s % 100000 + i}", "text": f, "static": bool(p.get("static"))}
                                   for i, f in enumerate(p["facts"])]
            if mode == "conversation":
                out["conversation_id"] = p.get("conversation_id") or "conv-simulated"
            return out
        if capability == "memory.search":
            return {"results": [{"id": f"mem_sim_{s % 100000 + i}", "text": f"Simulated memory {i + 1} about {p.get('query')}",
                                 "kind": "memory", "similarity": round(0.9 - i * 0.1, 3), "updated_at": "2026-09-08T00:00:00Z",
                                 "metadata": {}, "document_ids": [f"doc_sim_{s % 100000}"]} for i in range(3)],
                    "count": 3, "timing_ms": 120}
        if capability == "memory.profile":
            static = ["Simulated static fact: the subject runs on HubSpot"]
            dynamic = ["Simulated recent fact: asked about pricing last week"]
            return {"static": static, "dynamic": dynamic, "buckets": {}, "results": [],
                    "context": "Known:\n- " + static[0] + "\nRecent:\n- " + dynamic[0], "count": 2}
        if capability == "memory.list":
            return {"memories": [{"id": f"mem_sim_{s % 100000 + i}", "text": f"Simulated memory {i + 1}", "static": i == 0,
                                  "forgotten": False, "inferred": False, "version": 1, "created_at": "2026-09-08T00:00:00Z",
                                  "updated_at": "2026-09-08T00:00:00Z", "metadata": {}, "document_ids": []} for i in range(3)],
                    "count": 3, "page": p.get("page") or 1, "total": 3, "total_pages": 1}
        if capability == "memory.forget":
            if p.get("query"):
                dry = bool(p.get("dry_run"))
                return {"forgotten": 0 if dry else 2, "dry_run": dry, "matched": 2, "summary": "Simulated: 2 memories matched.",
                        "memories": [{"id": f"mem_sim_{s % 100000 + i}", "text": f"Simulated memory {i + 1}", "score": 0.8} for i in range(2)],
                        "batch_id": None if dry else f"fb_sim_{s % 1000}"}
            return {"forgotten": 1, "dry_run": False, "memory_id": p.get("memory_id"), "document_id": p.get("document_id")}
        if capability == "aeo.keywords":
            kws = p.get("keywords") or [p.get("keyword") or "simulated"]
            return {"keywords": [{"keyword": k, "ai_search_volume": 100 + (s + i) % 900} for i, k in enumerate(kws)]}
        if capability == "aeo.mentions":
            return {"target": p.get("domain") or p.get("keyword") or "", "platform": p.get("platform") or "google",
                    "mentions": [{"question": f"Simulated question {i + 1}", "answer": "Simulated answer.",
                                  "sources": [{"domain": "source.example.com", "url": "https://source.example.com"}]}
                                 for i in range(3)]}
        if capability == "reviews.search":
            return {"place": {"name": "Simulated place", "rating": 4.4, "reviews_count": 120},
                    "reviews": [{"author": "A. Reviewer", "rating": 4 + i % 2, "text": "Simulated review text."}
                                for i in range(3)]}
        return {}
