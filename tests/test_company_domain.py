from types import SimpleNamespace

import pytest

from app.adapters import apify, apollo, icypeas
from app.adapters.links import company_domain
from app.usage_guidance import next_steps

LINKEDIN_PAGE = "https://www.linkedin.com/company/sovereigngrowthsystems/services/request-proposal"
BOOKING_LINK = "https://calendly.com/arsenii-dobr/30-min-demo-moreya-ai"


def _run(capability, input, result, status="succeeded"):
    return SimpleNamespace(capability=capability, input=input, result=result, status=status, endpoint=None)


@pytest.mark.parametrize("domain, website, name", [
    ("linkedin.com", LINKEDIN_PAGE, "SOVEREIGN GROWTH SYSTEMS"),
    ("calendly.com", BOOKING_LINK, "Moreya AI"),
    ("linktr.ee", "https://linktr.ee/zaptron", "Zaptron"),
    ("blue-candle.myshopify.com", "https://blue-candle.myshopify.com", "Blue Candle"),
    ("google.com", "https://sites.google.com/view/atelier-nord", "Atelier Nord"),
    ("instagram.com", "instagram.com/qreodigital", "Qreo Digital"),
    ("calendly.com", "https://calendly.com/calendly-experts", "Calendly Experts Agency"),
    ("linkedin.com", "", "Sovereign Growth Systems"),
])
def test_a_page_on_a_platform_is_not_the_company_domain(domain, website, name):
    assert company_domain(domain, website, name) == ""


@pytest.mark.parametrize("domain, website, name", [
    ("nexarisai.com", "https://nexarisai.com/", "Nexaris AI Agency"),
    ("shop.acme.co.uk", "https://shop.acme.co.uk/about", "Acme"),
    ("linkedin.com", "https://www.linkedin.com", "LinkedIn"),
    ("calendly.com", "http://www.calendly.com/", "Calendly"),
    ("amazon.com", "http://www.aws.amazon.com", "Amazon Web Services"),
    ("cal.com", "", "Cal.com, Inc."),
])
def test_a_company_keeps_its_own_domain(domain, website, name):
    assert company_domain(domain, website, name) == domain


def test_no_domain_stays_empty():
    assert company_domain("", LINKEDIN_PAGE, "Anyone") == ""
    assert company_domain(None) == ""


def test_the_lead_database_rows_drop_a_platform_host():
    assert icypeas._company_row({"name": "SOVEREIGN GROWTH SYSTEMS", "website": LINKEDIN_PAGE})["domain"] == ""
    kept = icypeas._company_row({"name": "Nexaris AI Agency", "website": "https://nexarisai.com/"})
    assert kept["domain"] == "nexarisai.com" and kept["website"] == "https://nexarisai.com/"
    assert icypeas._company_row({"name": "Moreya AI", "website": BOOKING_LINK})["website"] == BOOKING_LINK
    person = icypeas._person_row({"firstname": "Arsenii", "lastname": "Dobriushyn", "lastCompanyName": "Moreya AI",
                                  "lastCompanyWebsite": BOOKING_LINK})
    assert person["company_domain"] == "" and person["current_company"] == "Moreya AI"
    employee = icypeas._person_row({"firstname": "Ada", "lastname": "Lovelace", "lastCompanyName": "LinkedIn",
                                    "lastCompanyWebsite": "https://www.linkedin.com"})
    assert employee["company_domain"] == "linkedin.com"


def test_the_apollo_rows_drop_a_platform_host():
    row = apollo._company_search_row({"name": "Moreya AI", "primary_domain": "calendly.com", "website_url": BOOKING_LINK})
    assert row["domain"] == "" and row["website"] == BOOKING_LINK
    assert apollo._company_search_row({"name": "Calendly", "primary_domain": "calendly.com",
                                       "website_url": "http://www.calendly.com"})["domain"] == "calendly.com"
    assert apollo._company_search_row({"name": "Company Inc", "website_url": "http://www.company.com"})["domain"] == "company.com"


def test_the_linkedin_route_rows_drop_a_platform_host():
    assert apify._company_row({"name": "SOVEREIGN GROWTH SYSTEMS", "website": LINKEDIN_PAGE})["domain"] == ""
    assert apify._company_row({"name": "Acme", "website": "https://jobs.acme.com/open"})["domain"] == "acme.com"


def test_company_search_never_hands_a_platform_host_to_the_next_step():
    result = {"companies": [
        {"name": "Nexaris AI Agency", "domain": "nexarisai.com", "website": "https://nexarisai.com/"},
        {"name": "SOVEREIGN GROWTH SYSTEMS", "domain": "linkedin.com", "website": LINKEDIN_PAGE},
        {"name": "Moreya AI", "domain": "", "website": BOOKING_LINK},
    ]}
    enrich, people = next_steps(_run("company.search", {"query": "ai agency", "limit": 3}, result))
    assert enrich["inputs"] == [{"domain": "nexarisai.com"}]
    assert people["input"]["company_domains"] == ["nexarisai.com"]
    assert "2 of the 3 companies carry no website of their own" in people["note"]
    assert "linkedin.com" not in str([enrich, people]) and "calendly.com" not in str([enrich, people])


def test_company_search_with_only_platform_pages_suggests_nothing():
    result = {"companies": [{"name": "Moreya AI", "domain": "calendly.com", "website": BOOKING_LINK}]}
    assert next_steps(_run("company.search", {"query": "Moreya AI"}, result)) == []


def test_people_rows_at_a_platform_page_ask_for_the_domain_instead_of_a_lookup():
    rows = {"people": [{"name": "Arsenii Dobriushyn", "current_company": "Moreya AI", "company_domain": "calendly.com"}]}
    [step] = next_steps(_run("people.search", {}, rows))
    assert step["capability"] == "company.search" and step["input"]["query"] == "Moreya AI"
    staff = {"people": [{"name": "Ada Lovelace", "current_company": "LinkedIn", "company_domain": "linkedin.com"}]}
    [find] = next_steps(_run("people.search", {}, staff))
    assert find["inputs"] == [{"first_name": "Ada", "last_name": "Lovelace", "company_domain": "linkedin.com"}]


def test_enrich_steps_skip_a_platform_host():
    company = {"name": "Moreya AI", "domain": "calendly.com", "website": BOOKING_LINK}
    assert next_steps(_run("company.enrich", {}, {"company": company})) == []
    person = {"person": {"first_name": "Arsenii", "last_name": "Dobriushyn"}, "company": company}
    assert next_steps(_run("person.enrich", {"linkedin_url": "linkedin.com/in/x"}, person)) == []
    asked = next_steps(_run("company.enrich", {"domain": "acme.com"}, {"company": {"name": "Acme"}}))
    assert asked[0]["input"]["company_domains"] == ["acme.com"]
