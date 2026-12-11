
from app.adapters import apify
from app.adapters.apify import ApifyAdapter, _company_jobs_input, _job_title_query, _titled_jobs
from app.adapters.base import RawProviderResponse
from app.pricing import price


def _titles(query, titles):
    return [j["title"] for j in _titled_jobs({"query": query}, [{"title": t} for t in titles])]


def test_multi_word_title_goes_out_as_an_exact_phrase():
    assert _company_jobs_input({"query": "asset manager"})["jobTitles"] == ['"asset manager"']
    assert _company_jobs_input({"query": "  NetSuite   Administrator "})["jobTitles"] == ['"NetSuite Administrator"']
    assert _company_jobs_input({"query": "SDR"})["jobTitles"] == ["SDR"]
    assert "jobTitles" not in _company_jobs_input({"company": "https://www.linkedin.com/company/x/", "query": "  "})
    for q in ('"asset manager" renewables', '"web scraping" OR "crawler"', "sales OR marketing",
              "engineer NOT sales", "(sales OR marketing) manager", "legal AND ops"):
        assert _job_title_query(q) == q
    assert _job_title_query("“asset manager” solar") == '"asset manager" solar'
    assert _job_title_query("sales or marketing") == '"sales or marketing"'


def test_region_names_go_to_linkedin_geo_ids():
    geo = lambda loc: _company_jobs_input({"query": "engineer", "location": loc})
    assert geo("United Kingdom") == {"maxItems": 20, "sortBy": "date", "jobTitles": ["engineer"], "geoIds": ["101165590"]}
    assert geo("UK")["geoIds"] == ["101165590"]
    assert geo(" european  union ")["geoIds"] == ["91000000"] and geo("EU")["geoIds"] == ["91000000"]
    assert geo("Europe")["geoIds"] == ["100506914"]
    assert geo("EMEA")["geoIds"] == ["91000007"]
    assert geo("APAC")["geoIds"] == ["91000003"]
    assert geo("Worldwide")["geoIds"] == ["92000000"]
    assert geo("USA")["geoIds"] == ["103644278"]
    for text in ("United States", "Paris, France", "Virginia, United States", "Spain"):
        assert geo(text)["locations"] == [text] and "geoIds" not in geo(text)


def test_postings_without_the_title_words_are_dropped():
    assert _titles("asset manager", ["Area Manager Spagna – Beverage", "F&B Project Manager ", "Asset Manager",
                                     "Senior Asset Manager", "Technical/Commercial PV Asset Manager"]) == \
        ["Asset Manager", "Senior Asset Manager", "Technical/Commercial PV Asset Manager"]
    assert _titles("NetSuite Administrator", ["Expense Administrator", "Contract Administrator", "Sr. NetSuite Administrator",
                                              "Business Systems Analyst /NetSuite Administrator"]) == \
        ["Sr. NetSuite Administrator", "Business Systems Analyst /NetSuite Administrator"]
    assert _titles("legal engineer", ["Cloud Engineer", "Data Engineer", "Commercial Counsel, Contract Infrastructure",
                                      "Legal Engineer Manager, Paris", "Legal Engineer (Energy or Tax)"]) == \
        ["Legal Engineer Manager, Paris", "Legal Engineer (Energy or Tax)"]
    assert _titles("Chef de projet IA", ["Consultant Manager - Chef de Projet Salesforce F/H", "IAM Architect",
                                         "Chef de projet IA/Data - H/F", "Product Owner - Chef de Projet IA - Paris [CDI]"]) == \
        ["Chef de projet IA/Data - H/F", "Product Owner - Chef de Projet IA - Paris [CDI]"]
    assert _titles("ingenieur acoustique", ["Ingénieur Vibration et Acoustique (H/F)", "Acousticien F/H"]) == \
        ["Ingénieur Vibration et Acoustique (H/F)"]
    assert _titles("VP Sales", ["VP of Sales", "Sales Associate"]) == ["VP of Sales"]
    assert _titles("account executives", ["Senior Account Executive", "Accounting Executive"]) == ["Senior Account Executive"]
    assert _titles("process engineer", ["Processes Engineer", "Process Engineering Manager"]) == ["Processes Engineer"]
    assert _titles("GTM Engineer", ["GTM ENGINEER - Systems and Infrastructure"]) == ["GTM ENGINEER - Systems and Infrastructure"]
    assert _titles("agent de propreté", [
        "Agent / Agente de propreté de locaux", "AGENT DE PROPRETÉ BASE VIE DE CHANTIER (H/F)",
        "AGENT DE PROPRETE (H/F)", "Agent de propreté / manutention avec CACES 3 H/F",
        "Sommelier- Shipboard", "Assistant Maître D- Shipboard", "Geopolitical Risk Advisor",
        "French-English Customer Service Representative – Remote", "Roll Forming Machine Operator ",
        "Maître d'hôtel (NB/H/F)"]) == [
        "Agent / Agente de propreté de locaux", "AGENT DE PROPRETÉ BASE VIE DE CHANTIER (H/F)",
        "AGENT DE PROPRETE (H/F)", "Agent de propreté / manutention avec CACES 3 H/F"]
    jobs = [{"title": "Anything"}, {"title": "At all"}]
    assert _titled_jobs({"company": "stripe"}, jobs) == jobs


def test_caller_boolean_queries_check_only_the_quoted_titles():
    assert _titles('"asset manager" renewables', ["Asset Manager", "Renewables Analyst"]) == ["Asset Manager"]
    assert _titles('"asset manager" (solar OR wind)', ["Asset Manager"]) == ["Asset Manager"]
    assert _titles('("legal ops" OR "legal operations") paris', ["Legal Operations Lead", "Juriste"]) == ["Legal Operations Lead"]
    assert _titles('"web scraping" OR "data scraping" OR "browser automation"',
                   ["Senior Python Data Scraping Engineer (Freelance)",
                    "Engineering Lead, Agentic Execution (AI Agents & Automation)",
                    "Senior Software Engineer, Browser Automation"]) == \
        ["Senior Python Data Scraping Engineer (Freelance)", "Senior Software Engineer, Browser Automation"]
    assert _titles('"NVH" OR "acoustique" OR "vibro-acoustique"',
                   ["Office & Guest Ambassador", "Plafiste confirmé",
                    "Stage : Outils IA-ML pour la simulation (3D) en vibro-acoustique automobile"]) == \
        ["Stage : Outils IA-ML pour la simulation (3D) en vibro-acoustique automobile"]
    assert _titles('"legal ops" OR compliance', ["Legal Ops Manager", "Compliance Officer", "Juriste"]) == \
        ["Legal Ops Manager", "Compliance Officer"]
    assert _titles("(sales OR marketing) manager", ["Sales Manager", "Marketing Manager", "Marketing Lead", "Manager"]) == \
        ["Sales Manager", "Marketing Manager"]
    assert _titles("sales manager OR account executive", ["Sales Manager", "Account Executive", "Sales Executive"]) == \
        ["Sales Manager", "Account Executive"]
    assert _titles("engineer NOT sales", ["Sales Engineer", "Software Engineer"]) == ["Sales Engineer", "Software Engineer"]
    assert _titles('"asset manager', ["Asset Manager", "Manager"]) == ["Asset Manager"]
    assert _titles("(asset manager", ["Asset Manager", "Manager"]) == ["Asset Manager"]
    assert _titles("asset) manager OR", ["Asset Manager", "Manager"]) == ["Asset Manager"]


class _Http:
    def __init__(self, code, body):
        self.status_code, self._body = code, body
        self.headers, self.text, self.content = {}, "", b"[]"

    def json(self):
        return self._body


def _run_jobs(monkeypatch, payload, titles):
    sent = []
    run = {"id": "r1", "status": "SUCCEEDED", "defaultDatasetId": "d1"}

    def post(url, params=None, json=None, **kw):
        sent.append(json)
        return _Http(201, {"data": run})

    def get(url, params=None, **kw):
        if "/datasets/" in url:
            return _Http(200, [{"title": t, "company": {"name": "Acme"}, "linkedinUrl": f"https://li/jobs/{i}"}
                               for i, t in enumerate(titles)])
        return _Http(200, {"data": run})

    monkeypatch.setattr(apify.httpx, "post", post)
    monkeypatch.setattr(apify.httpx, "get", get)
    a = ApifyAdapter(0)
    p = a.validate_input("company.jobs", payload)
    return a, p, a.execute("company.jobs", p, None), sent[0]




def test_every_posting_dropped_is_a_free_no_match_that_says_why(monkeypatch):
    a, p, r, _ = _run_jobs(monkeypatch, {"query": "capture manager", "limit": 20}, ["Loan Processor", "Retail Manager"])
    miss = a.classify("company.jobs", r)
    assert miss.kind == "no_match" and not miss.billable
    assert "LinkedIn returned 2 postings, none with the query words in its title" in miss.detail
    empty = a.classify("company.jobs", RawProviderResponse(200, {"items": [], "raw_items": 0}, 1))
    assert empty.kind == "no_match" and empty.detail == "actor returned no items"
