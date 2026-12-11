"""Free, deterministic guidance shared by REST and MCP receipts."""
import re
import unicodedata
from urllib.parse import unquote

ROUTING_HINT = (
    'Use provider="auto" for capabilities unless you deliberately need one provider. '
    'Pinning a provider disables cross-provider fallback even when allow_fallback=true, except on a lookup '
    '(find, verify, phone, enrich), where the pinned provider goes first and the rest follow; '
    'routing.prefer tries one provider first and keeps the fallback. '
    'max_cost must cover each alternative’s full input-specific quote; a cheapest-route cap can exclude fallback.'
)
PEOPLE_HINTS = [
    'For a target-company list, first discover and qualify company domains against every required criterion '
    '(industry, size, technology, location). A generic company search does not prove those criteria.',
    'On auto routing the lead database answers first: cheap rows (name, title, company, LinkedIn URL) without emails. '
    'routing.prefer apollo runs Apollo first, with the other routes behind it, and returns a known company\'s people '
    'with their work email; it needs company_domains, company names, or person_ids from a preview.',
    'Search relevant title variants together. Broaden seniority only if the targeting permits it; '
    'keep the employer constraint and do not infer employee location from company headquarters.',
    'An email is returned only by the apollo route, when available. Review the role, use contact.find only for missing emails '
    'with real names and the employer domain, then contact.verify before outreach. A profile is not a verified email.',
]


def capability_hints(capability: str) -> list[str]:
    return [ROUTING_HINT, *(PEOPLE_HINTS if capability == 'people.search' else [])]


def run_hints(run) -> list[str]:
    if run.endpoint or run.status in ('blocked', 'cancelled'):
        return []
    opts = run.routing_opts or {}
    hints = []
    if opts.get('provider', 'auto') != 'auto':
        hints.append('This request pinned a provider, so no cross-provider fallback is possible, even with '
                     'allow_fallback=true. Use routing.provider="auto" to allow eligible alternatives within max_cost.')
    elif not opts.get('allow_fallback', True):
        hints.append('Fallback was disabled. Set routing.allow_fallback=true to allow eligible alternatives within max_cost.')
    skipped = [s['provider'] for s in opts.get('skipped') or []]
    if skipped:
        hints.append(f"Not tried on this run: {', '.join(skipped)} (this month's platform credits are used; back at the "
                     'next cycle). See skipped. A miss here does not cover them, and inspect shows executable false '
                     'on their offers until then.')
    if run.capability == 'people.search' and run.status in ('failed', 'no_match', 'timed_out'):
        if not any((run.input or {}).get(k) for k in ('companies', 'company_domains', 'person_ids')):
            hints.append(PEOPLE_HINTS[1])
        if run.status == 'no_match':
            hints.append('No match is not proof that no relevant person exists. Check the employer domain, '
                         'broaden equivalent title variants once, and remove only optional filters. '
                         'Preserve the original targeting criteria; do not repeat an unchanged miss.')
    return hints



SENDABLE = {'valid', 'verified', 'deliverable'}
BATCH_MAX = 200


def _step(goal: str, capability: str, input: dict | None = None, *, inputs: list | None = None,
          call: str = 'run', note: str = '', routing: dict | None = None) -> dict:
    step = {'goal': goal, 'call': call, 'capability': capability}
    if inputs is not None:
        step['inputs'] = inputs[:BATCH_MAX]
    else:
        step['input'] = input or {}
    if routing:
        step['routing'] = routing
    if note:
        step['note'] = note
    return step


def _domain(value) -> str:
    d = str(value or '').strip().lower()
    for prefix in ('https://', 'http://', 'www.'):
        d = d.removeprefix(prefix)
    return d.split('/')[0]


_HONORIFICS = {'dr', 'mr', 'mrs', 'ms', 'mx', 'prof', 'sir', 'dame'}
_SUFFIXES = {'jr', 'sr', 'ii', 'iii', 'iv', 'phd', 'dphil', 'md', 'mba', 'cpa', 'pe', 'esq', 'jd', 'cfa', 'cfp',
             'dds', 'dvm', 'rn', 'pmp', 'msc', 'bsc', 'mph', 'edd', 'llm', 'pharmd', 'facs', 'frcs'}
_PROFILE_SLUG = re.compile(r'(?:crunchbase\.com/person|linkedin\.com/in)/([^/?#]+)')


def _bare(word: str) -> str:
    return word.lower().replace('.', '')


def _fold(text: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFKD', text) if not unicodedata.combining(c)).lower()


def _is_initial(word: str) -> bool:
    """K, K. or J.R.: a last name a lookup cannot use."""
    return len(word.replace('.', '')) <= 1 or re.fullmatch(r'(?:[^\W\d_]\.)+', word) is not None


def _name_words(text) -> list[str]:
    """The words of a name without what surrounds it: 'Dr. Hunter (Hunt) Moore, PhD, PE' -> Hunter Moore.
    Everything after a comma goes (credentials, or a 'Last, First' order that cannot be read safely)."""
    s = re.sub(r'\([^)]*\)|"[^"]*"|“[^”]*”', ' ', str(text or '').split(',')[0])
    words = s.split()
    while len(words) > 1 and _bare(words[0]) in _HONORIFICS:
        words.pop(0)
    while len(words) > 1 and _bare(words[-1]) in _SUFFIXES:
        words.pop()
    return words


def _slug_last_name(urls, initial: str) -> str:
    """The last name a Crunchbase or LinkedIn profile slug spells out where the name gives only its
    initial: crunchbase.com/person/henry-wells-b426 -> Wells. '' when no slug spells one that starts
    with that initial (henry-w-b426, hwells)."""
    for url in urls:
        m = _PROFILE_SLUG.search(str(url or '').lower())
        if not m:
            continue
        words = [w for w in unquote(m.group(1)).split('-') if w]
        while words and (any(ch.isdigit() for ch in words[-1]) or words[-1] in _SUFFIXES):
            words.pop()
        if len(words) >= 2 and len(words[-1]) > 1 and words[-1].isalpha() and _fold(words[-1])[0] == _fold(initial):
            return words[-1].capitalize()
    return ''


def person_name(row: dict) -> tuple[str, str]:
    """(first name, last name) to look a person's email up with, or ('', '') when the row has no last
    name a lookup can use. The row's own first_name and last_name first, else its full name: first
    word and last word, once titles, nicknames and credentials are off (2026-12-03: 'Hunter Moore,
    PhD, PE' went to contact.find as last name 'PE'). A last name that is only an initial is read
    from the profile URL's slug when it spells one, else the person is left out, never sent as 'K.'."""
    first = str(row.get('first_name') or '').strip()
    last = ' '.join(_name_words(row.get('last_name')))
    if not (first and last):
        words = _name_words(row.get('name'))
        if len(words) < 2:
            return '', ''
        first, last = words[0], words[-1]
    if _is_initial(last):
        last = _slug_last_name((row.get('crunchbase_url'), row.get('linkedin_url'), row.get('crunchbase'),
                                row.get('linkedin')), last[0])
    return (first, last) if first and last else ('', '')


def _own_domain(value, website='', name='') -> str:
    """_domain(value), or '' when it is a platform's host and not the company's
    own site (a LinkedIn page, a booking link): a step filled with it would
    look up that platform's staff. The rule is adapters.links.company_domain."""
    from .adapters.links import company_domain
    return company_domain(_domain(value), website or '', name or '')


def _row_domain(row: dict) -> str:
    company = row.get('company') if isinstance(row.get('company'), dict) else {}
    name = (company.get('name') or row.get('current_company') or row.get('company_name')
            or (row.get('company') if isinstance(row.get('company'), str) else ''))
    return _own_domain(row.get('company_domain') or row.get('domain') or company.get('domain'),
                       company.get('website'), name)


def next_steps(run) -> list[dict]:
    """The calls that usually follow this run, with their input filled from the
    result (they carry the values, not placeholders), so an agent chains find -> verify -> enrich without re-reading the skill."""
    if run.endpoint or run.status not in ('succeeded', 'no_match'):
        return []
    rerun = _rerun_whole_waterfall(run)
    if rerun:
        return [rerun]
    rule = NEXT_STEPS.get(run.capability)
    if rule is None:
        return []
    result = run.result if isinstance(run.result, dict) else {}
    try:
        return rule(run.status, run.input or {}, result)[:3]
    except (AttributeError, TypeError, ValueError):
        return []


def _workspace_bps(run) -> int:
    """The rate the run's workspace pays, which its max_cost is stated in.
    Pay per call, the highest rate, for a run outside a session."""
    from sqlalchemy.orm import object_session

    from . import pricing
    try:
        db = object_session(run)
    except Exception:
        db = None
    if db is None or not getattr(run, 'organization_id', None):
        return pricing.PAYG_MARKUP_BPS
    return pricing.workspace_markup_bps(db, run.organization_id)


def _rerun_whole_waterfall(run) -> dict | None:
    """Lookups never need it:
    their cap is raised before the run (executor.full_waterfall_opts).
    The adapters quote list prices; the cap is in the workspace's terms, so
    the two meet the way the router compares them (2026-11-09: the step said
    the list price, which a pay per call workspace's run refuses)."""
    from .routing import attempts, full_waterfall, rank
    opts = getattr(run, 'routing_opts', None) or {}
    if run.status != 'no_match' or full_waterfall(run.capability) or opts.get('max_cost') in (None, ''):
        return None
    if opts.get('provider', 'auto') != 'auto' or not opts.get('allow_fallback', True):
        return None
    try:
        from . import billing, pricing
        from .adapters import get_adapter
        cap = billing.to_micro(opts['max_cost'])
        prices = []
        for choice in rank(run.capability, opts.get('strategy', 'best_value'), None)[:attempts(run.capability)]:
            try:
                adapter = get_adapter(choice.provider, run.capability)
                prices.append(int(adapter.quote(run.capability, adapter.validate_input(
                    run.capability, dict(run.input or {}))).price_micro))
            except Exception:
                continue
        bps = _workspace_bps(run) if prices else pricing.PAYG_MARKUP_BPS
    except Exception:
        return None
    if not prices or max(prices) <= pricing.to_list_micro(cap, bps):
        return None
    needed = billing.from_micro(pricing.at_workspace_markup(max(prices), bps))
    return _step(f'rerun with max_cost {needed} so every provider tries this input', run.capability,
                 dict(run.input or {}), routing={'max_cost': needed},
                 note=f'max_cost {opts["max_cost"]} kept the dearer providers out of the waterfall. '
                      f'Rerun once at {needed} within the user\'s budget; the same cap again gives the same miss.')


def _contact_find(status, p, r):
    if status == 'no_match':
        first, last, domain = p.get('first_name'), p.get('last_name'), _domain(p.get('company_domain'))
        if not (first and last and domain):
            return []
        return [_step('confirm the person still works there and get their email from the lead database',
                      'people.search', {'query': f'{first} {last}', 'company_domains': [domain], 'limit': 3},
                      note='Set routing.prefer="apollo" to get the work email in the same call when Apollo holds it. '
                           'If company.enrich shows a different primary domain, rerun contact.find with it.')]
    email = r.get('email')
    if not email:
        return []
    if str(r.get('status') or '').lower() not in SENDABLE:
        return [_step('verify the address before any send', 'contact.verify', {'email': email},
                      note='Only valid is sendable; risky, catch_all and unknown need this check.')]
    return [_step("get the person's profile and role history", 'person.enrich', {'email': email}),
            _step("find the person's phone number", 'contact.phone', {'email': email})]


def _contact_verify(status, p, r):
    email = r.get('email') or p.get('email')
    if status != 'succeeded' or not email or str(r.get('status') or '').lower() not in SENDABLE:
        return []
    return [_step("get the person's profile and role history", 'person.enrich', {'email': email})]


_FIND_NOTE = "A miss is free; set max_cost to inspect's waterfall.max_cost_for_all."


def _find_inputs(rows) -> tuple[list[dict], int]:
    """contact.find inputs for the rows that carry an employer domain, and how many of those were
    left out because their name gives no last name a lookup can use (person_name)."""
    find, unnamed = [], 0
    for row in rows:
        domain = _row_domain(row)
        if not domain:
            continue
        first, last = person_name(row)
        if first and last:
            find.append({'first_name': first, 'last_name': last, 'company_domain': domain})
        else:
            unnamed += 1
    return find, unnamed


def _left_out(n: int) -> str:
    return f' {n} left out: their name gives no full last name to look up.' if n else ''


def _people_search(status, p, r):
    if status != 'succeeded':
        return []
    people = [x for x in (r.get('people') or []) if isinstance(x, dict)]
    if r.get('preview'):
        ids = [str(x['person_id']) for x in people if x.get('person_id')][:25]
        return [_step('reveal the people you pick: full name, LinkedIn URL and work email', 'people.search',
                      {'person_ids': ids},
                      note='Each person revealed is charged: keep only the ids you want.')] if ids else []
    steps = []
    verify = [{'email': row['email']} for row in people
              if row.get('email') and str(row.get('email_status') or '').lower() not in SENDABLE]
    find, unnamed = _find_inputs(row for row in people if not row.get('email'))
    if find:
        steps.append(_step(f'find the work email of the {len(find)} people without one', 'contact.find',
                           inputs=find, call='batch_run', note=_FIND_NOTE + _left_out(unnamed)))
    elif people and not unnamed and not any(row.get('email') for row in people):
        steps.append(_step('these rows carry no company domain: resolve the employer domain first, then '
                           'contact.find each person with it', 'company.search',
                           {'query': str(people[0].get('current_company') or ''), 'limit': 3}))
    if verify:
        steps.append(_step(f'verify the {len(verify)} emails that are not marked valid', 'contact.verify',
                           inputs=verify, call='batch_run'))
    if r.get('has_more') and r.get('next_cursor'):
        steps.append(_step('get the next page of the same search', 'people.search',
                           {**p, 'cursor': r['next_cursor']}))
    return steps


def _funding_companies(status, p, r):
    rows = [c for c in (r.get('companies') or []) if isinstance(c, dict) and c.get('id')]
    if status != 'succeeded' or not rows:
        return []
    steps = [_step('list the founders and CEOs of these companies', 'funding.people',
                   {'company_ids': [c['id'] for c in rows][:BATCH_MAX], 'roles': ['founder', 'ceo'], 'limit': min(len(rows) * 2, BATCH_MAX)},
                   note='Billed per person returned. Rows carry LinkedIn and the employer domain, no email.')]
    if r.get('has_more') and r.get('next_cursor'):
        steps.append(_step('get the next page of the same search', 'funding.companies', {**p, 'cursor': r['next_cursor']}))
    return steps


def _funding_people(status, p, r):
    if status != 'succeeded':
        return []
    find, unnamed = _find_inputs(row for row in r.get('people') or [] if isinstance(row, dict))
    steps = []
    if find:
        steps.append(_step(f'find the work email of the {len(find)} people', 'contact.find', inputs=find, call='batch_run',
                           note=_FIND_NOTE + _left_out(unnamed)))
    if r.get('has_more') and r.get('next_cursor'):
        steps.append(_step('get the next page of the same search', 'funding.people', {**p, 'cursor': r['next_cursor']}))
    return steps


def _company_enrich(status, p, r):
    company = r.get('company') if isinstance(r.get('company'), dict) else {}
    domain = _own_domain(company.get('domain'), company.get('website'), company.get('name')) or _domain(p.get('domain'))
    if status != 'succeeded' or not domain:
        return []
    return [_step('list the people at this company', 'people.search',
                  {'company_domains': [domain], 'titles': [], 'limit': 10},
                  note='Fill titles with the roles you target.'),
            _step('check what they are hiring for', 'company.jobs', {'domain': domain, 'limit': 10}),
            _step('see their tech stack', 'company.technologies', {'domain': domain})]


def _company_search(status, p, r):
    rows = [c for c in (r.get('companies') or []) if isinstance(c, dict)]
    found = [_own_domain(c.get('domain') or c.get('website'), c.get('website'), c.get('name')) for c in rows]
    domains = list(dict.fromkeys(d for d in found if d))
    if status != 'succeeded' or not domains:
        return []
    without = found.count('')
    left_out = (f' {without} of the {len(rows)} companies carry no website of their own and are left out.'
                if without else '')
    return [_step(f'qualify the {len(domains)} companies (industry, size, location)', 'company.enrich',
                  inputs=[{'domain': d} for d in domains], call='batch_run'),
            _step('list the people at these companies', 'people.search',
                  {'company_domains': domains[:BATCH_MAX], 'titles': [], 'limit': 25},
                  note='Fill titles with the roles you target.' + left_out)]


def _person_enrich(status, p, r):
    person = r.get('person') if isinstance(r.get('person'), dict) else {}
    company = r.get('company') if isinstance(r.get('company'), dict) else {}
    if status != 'succeeded':
        return []
    steps = []
    first, last = person_name(person)
    domain = _own_domain(company.get('domain') or person.get('company_domain'), company.get('website'),
                         company.get('name'))
    if not (person.get('email') or p.get('email')) and first and last and domain:
        steps.append(_step('find their work email', 'contact.find',
                           {'first_name': first, 'last_name': last, 'company_domain': domain}))
    if domain:
        steps.append(_step('enrich their company', 'company.enrich', {'domain': domain}))
    return steps


def _watch_again(capability, goal):
    def rule(status, p, r):
        if status != 'succeeded':
            return []
        return [_step(goal, capability, p, call='watch',
                      note='The first call keys every record; a refresh with watch_id returns only what changed.')]
    return rule


def _count(post: dict) -> float:
    n = post.get('comments', post.get('comment_count'))
    return n if isinstance(n, (int, float)) else 0


def _posts(status, p, r):
    posts = [x for x in (r.get('posts') or []) if isinstance(x, dict) and x.get('url')]
    if status != 'succeeded' or not posts:
        return []
    top = max(posts, key=_count)
    return [_step('read who commented on the most discussed post', 'social.comments',
                  {'url': top['url'], 'limit': 25})]


NEXT_STEPS = {
    'contact.find': _contact_find,
    'contact.verify': _contact_verify,
    'people.search': _people_search,
    'company.enrich': _company_enrich,
    'company.search': _company_search,
    'funding.companies': _funding_companies,
    'funding.people': _funding_people,
    'person.enrich': _person_enrich,
    'social.posts': _posts,
    'social.search': _posts,
    'company.jobs': _watch_again('company.jobs', 'get only the new postings next time'),
    'news.search': _watch_again('news.search', 'get only the new articles next time'),
}


def merge_steps(per_item: list[list[dict]]) -> list[dict]:
    """A batch's next steps: the same follow-up across items becomes one batch_run."""
    merged: dict[tuple, dict] = {}
    for steps in per_item:
        for s in steps:
            if s['call'] == 'watch':
                continue
            key = (s['capability'], s['goal'] if 'inputs' in s else s['capability'])
            m = merged.setdefault(key, {'goal': s['goal'], 'call': 'batch_run', 'capability': s['capability'],
                                        'inputs': [], **({'routing': s['routing']} if s.get('routing') else {}),
                                        **({'note': s['note']} if s.get('note') else {})})
            m['inputs'].extend(s.get('inputs') or [s['input']])
    for m in merged.values():
        m['inputs'] = list({repr(sorted(i.items())): i for i in m['inputs']}.values())[:BATCH_MAX]
    return list(merged.values())[:3]
