"""Extraction templates for web.extract: the record a page type yields."""

_EVIDENCE = {"type": "string", "description": "The sentence or line on the page that supports this record, verbatim"}
_DATE = {"type": "string", "description": "ISO date YYYY-MM-DD when the page states one, else empty"}

_PERSON_ROW = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "title": {"type": "string", "description": "Role as printed, e.g. Program Manager, Deputy Program Manager"},
        "organization": {"type": "string", "description": "The office or command the page places the person in, as printed"},
        "unit": {"type": "string", "description": "Sub-unit, program or division when printed, e.g. PMW 130"},
        "status": {"type": "string", "enum": ["current", "former", "incoming", "unknown"],
                   "description": "current when the page presents the person as holding the role now"},
        "as_of_date": _DATE,
        "email": {"type": "string"},
        "phone": {"type": "string"},
        "profile_url": {"type": "string", "description": "A bio or profile link on the page, absolute URL"},
        "evidence_text": _EVIDENCE,
    },
    "required": ["name", "title", "evidence_text"],
}

TEMPLATES: dict[str, dict] = {
    "leadership_page": {
        "title": "Leadership or staff page",
        "description": "A command, office or company leadership page: every person listed with title, organization, unit and the date the page carries.",
        "schema": {"type": "object",
                   "properties": {"page_date": _DATE,
                                  "organization": {"type": "string", "description": "The organization the page belongs to"},
                                  "records": {"type": "array", "items": _PERSON_ROW}},
                   "required": ["records"]},
        "prompt": ("List every person the page presents as part of this organization's leadership or staff, with the title and "
                   "unit exactly as printed. Do not invent people or titles that are not on the page. Copy the supporting line "
                   "into evidence_text. Set status from how the page presents the role today."),
    },
    "official_bio": {
        "title": "Official biography",
        "description": "One person's official bio: current role and organization, when it was assumed, previous roles with dates.",
        "schema": {"type": "object",
                   "properties": {"page_date": _DATE,
                                  "records": {"type": "array", "items": {
                                      "type": "object",
                                      "properties": {
                                          "name": {"type": "string"},
                                          "title": {"type": "string"},
                                          "organization": {"type": "string"},
                                          "unit": {"type": "string"},
                                          "status": {"type": "string", "enum": ["current", "former", "incoming", "unknown"]},
                                          "assumed_date": _DATE,
                                          "previous_roles": {"type": "array", "items": {"type": "object", "properties": {
                                              "title": {"type": "string"}, "organization": {"type": "string"},
                                              "start_date": _DATE, "end_date": _DATE}}},
                                          "evidence_text": _EVIDENCE},
                                      "required": ["name", "title", "evidence_text"]}}},
                   "required": ["records"]},
        "prompt": ("Extract the person this biography is about: the role they hold now and where, the date they assumed it when "
                   "stated, and previous roles with dates. One record. Quote the sentence that states the current role."),
    },
    "org_chart": {
        "title": "Organization chart",
        "description": "An org chart or directory page: positions, who holds them, and who reports to whom.",
        "schema": {"type": "object",
                   "properties": {"page_date": _DATE,
                                  "records": {"type": "array", "items": {
                                      "type": "object",
                                      "properties": {
                                          "name": {"type": "string"},
                                          "title": {"type": "string"},
                                          "unit": {"type": "string"},
                                          "organization": {"type": "string"},
                                          "reports_to": {"type": "string", "description": "The name or title this position reports to"},
                                          "status": {"type": "string", "enum": ["current", "vacant", "acting", "unknown"]},
                                          "evidence_text": _EVIDENCE},
                                      "required": ["title", "evidence_text"]}}},
                   "required": ["records"]},
        "prompt": ("List every position on the chart with the person holding it when named, its unit, and what it reports to. "
                   "A box with no name is vacant, not a guess."),
    },
    "press_release": {
        "title": "Press release or news item",
        "description": "A release or article: the personnel and organizational events it reports, with dates.",
        "schema": {"type": "object",
                   "properties": {"page_date": _DATE,
                                  "headline": {"type": "string"},
                                  "records": {"type": "array", "items": {
                                      "type": "object",
                                      "properties": {
                                          "event_type": {"type": "string", "enum": ["appointment", "departure", "change_of_charge", "reorganization",
                                                                                     "award", "contract", "industry_day", "partnership", "mention", "other"],
                                                         "description": "mention when a person is only quoted or named in a role, with no change reported"},
                                          "name": {"type": "string", "description": "The person the event concerns, when named"},
                                          "title": {"type": "string"},
                                          "organization": {"type": "string"},
                                          "unit": {"type": "string"},
                                          "event_date": _DATE,
                                          "counterparty": {"type": "string", "description": "The other organization in a contract or partnership"},
                                          "link": {"type": "string", "description": "On a listing page, the absolute URL of the article this event comes from; empty when the page is the article"},
                                          "evidence_text": _EVIDENCE},
                                      "required": ["event_type", "evidence_text"]}}},
                   "required": ["records"]},
        "prompt": ("Extract each event the text reports: who took or left which role where and when, changes of charge, "
                   "reorganizations, contract awards, partnerships, industry days. One record per event, with the sentence "
                   "that states it. A person who is only quoted or named with a title is a mention, not a change: use "
                   "event_type mention and keep the title and unit as printed. Do not infer events the text does not state. "
                   "page_date is the publication date printed on the page, as YYYY-MM-DD; a quarter such as "
                   "October-December 2024 becomes the first day of that quarter; a year on its own (WEST 2026) is not a date, leave "
                   "page_date empty. On a listing page (a unit page, a news index) each event is a teaser: put the article's own "
                   "URL in link when the page links it, the listing URL otherwise, and leave event_date empty rather than guessing."),
    },
    "job_posting": {
        "title": "Job posting",
        "description": "One posting or a listing page: title, organization and office, location, dates, series and grade.",
        "schema": {"type": "object",
                   "properties": {"page_date": _DATE,
                                  "records": {"type": "array", "items": {
                                      "type": "object",
                                      "properties": {
                                          "title": {"type": "string"},
                                          "organization": {"type": "string"},
                                          "office": {"type": "string", "description": "The office, program or team named in the posting"},
                                          "location": {"type": "string"},
                                          "posted_date": _DATE,
                                          "close_date": _DATE,
                                          "series": {"type": "string", "description": "Occupational series or job family when printed"},
                                          "grade": {"type": "string"},
                                          "url": {"type": "string", "description": "The posting's own URL when the page links it"},
                                          "evidence_text": _EVIDENCE},
                                      "required": ["title", "evidence_text"]}}},
                   "required": ["records"]},
        "prompt": ("Extract each posting on the page with the organization and the office or program it names, the location, "
                   "the posted and close dates, series and grade when printed. Quote the line naming the office."),
    },
}


def resolve(template: str | None, schema: dict | None, prompt: str | None) -> tuple[str, dict, str]:
    """(template name, schema, prompt) for a request: a named template, or a
    custom schema (the name is then 'custom')."""
    if schema:
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ValueError("schema must be a JSON schema object (type: object).")
        return "custom", schema, prompt or "Extract the fields the schema describes from the page, verbatim where possible."
    if not template or template not in TEMPLATES:
        raise ValueError(f"template must be one of {', '.join(TEMPLATES)}, or pass a custom schema.")
    t = TEMPLATES[template]
    return template, t["schema"], (prompt or t["prompt"])
