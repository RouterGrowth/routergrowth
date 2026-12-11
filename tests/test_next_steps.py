from types import SimpleNamespace

import pytest

from app.usage_guidance import merge_steps, next_steps, person_name


def _run(capability, input, result, status='succeeded', endpoint=None):
    return SimpleNamespace(capability=capability, input=input, result=result, status=status, endpoint=endpoint)


def test_risky_email_points_at_verify_with_the_found_address():
    steps = next_steps(_run('contact.find', {'first_name': 'Ada', 'last_name': 'Lovelace', 'company_domain': 'acme.com'},
                            {'email': 'ada@acme.com', 'status': 'catch_all'}))
    assert steps == [{'goal': 'verify the address before any send', 'call': 'run', 'capability': 'contact.verify',
                      'input': {'email': 'ada@acme.com'},
                      'note': 'Only valid is sendable; risky, catch_all and unknown need this check.'}]


def test_valid_email_points_at_enrichment_not_verify():
    steps = next_steps(_run('contact.find', {}, {'email': 'ada@acme.com', 'status': 'valid'}))
    assert [s['capability'] for s in steps] == ['person.enrich', 'contact.phone']
    assert all(s['input'] == {'email': 'ada@acme.com'} for s in steps)


def test_contact_find_miss_suggests_the_lead_database_with_the_same_person():
    steps = next_steps(_run('contact.find', {'first_name': 'Ada', 'last_name': 'Lovelace',
                                             'company_domain': 'https://www.acme.com/'}, None, status='no_match'))
    assert steps[0]['capability'] == 'people.search'
    assert steps[0]['input'] == {'query': 'Ada Lovelace', 'company_domains': ['acme.com'], 'limit': 3}


def test_people_search_rows_become_one_contact_find_batch_and_a_next_page():
    result = {'people': [
        {'name': 'Ada Lovelace', 'company_domain': 'acme.com'},
        {'first_name': 'Alan', 'last_name': 'Turing', 'domain': 'bletchley.org'},
        {'name': 'Grace Hopper', 'company_domain': 'navy.mil', 'email': 'g@navy.mil', 'email_status': 'risky'},
        {'name': 'Mononym', 'company_domain': 'x.com'},
    ], 'has_more': True, 'next_cursor': 'c2'}
    steps = next_steps(_run('people.search', {'titles': ['CTO'], 'limit': 4}, result))
    find, verify, page = steps
    assert find['call'] == 'batch_run' and find['capability'] == 'contact.find'
    assert find['inputs'] == [{'first_name': 'Ada', 'last_name': 'Lovelace', 'company_domain': 'acme.com'},
                              {'first_name': 'Alan', 'last_name': 'Turing', 'company_domain': 'bletchley.org'}]
    assert verify['inputs'] == [{'email': 'g@navy.mil'}]
    assert page['input'] == {'titles': ['CTO'], 'limit': 4, 'cursor': 'c2'}


@pytest.mark.parametrize('row, expected', [
    ({'name': 'Hunter Moore, PhD, PE'}, ('Hunter', 'Moore')),
    ({'name': 'John Smith Jr.'}, ('John', 'Smith')),
    ({'name': 'Maria Lopez III'}, ('Maria', 'Lopez')),
    ({'name': 'Jane Doe Ph.D.'}, ('Jane', 'Doe')),
    ({'name': 'Dr. Ada Lovelace'}, ('Ada', 'Lovelace')),
    ({'name': 'Robert (Bob) Smith'}, ('Robert', 'Smith')),
    ({'name': 'Ludwig van Beethoven'}, ('Ludwig', 'Beethoven')),
    ({'name': 'Jack Ma'}, ('Jack', 'Ma')),
    ({'name': 'Henry W.', 'crunchbase_url': 'https://www.crunchbase.com/person/henry-wells-b426'}, ('Henry', 'Wells')),
    ({'name': 'Henry W', 'linkedin_url': 'linkedin.com/in/henry-wells-12345678/'}, ('Henry', 'Wells')),
    ({'name': 'José G.', 'linkedin_url': 'https://www.linkedin.com/in/jos%C3%A9-garc%C3%ADa-9a8b7c6d'}, ('José', 'García')),
    ({'first_name': 'Henry', 'last_name': 'W.', 'linkedin_url': 'https://linkedin.com/in/henry-wells'}, ('Henry', 'Wells')),
    ({'first_name': 'Alan', 'last_name': 'Turing, OBE'}, ('Alan', 'Turing')),
    ({'first_name': 'Luis', 'last_name': 'de la Cruz'}, ('Luis', 'de la Cruz')),
    ({'name': 'Henry W.'}, ('', '')),
    ({'name': 'Henry W.', 'crunchbase_url': 'https://www.crunchbase.com/person/henry-w-b426'}, ('', '')),
    ({'name': 'Henry W.', 'linkedin_url': 'https://www.linkedin.com/in/hwells'}, ('', '')),
    ({'name': 'Henry W.', 'linkedin_url': 'https://www.linkedin.com/in/henry-lee-123'}, ('', '')),
    ({'name': 'Henry J.R.'}, ('', '')),
    ({'name': 'Mononym'}, ('', '')),
    ({'name': 'Moore, Hunter'}, ('', '')),
    ({'name': 'Dr. Who'}, ('', '')),
])
def test_person_name_splits_a_full_name_for_contact_find(row, expected):
    assert person_name(row) == expected


def test_people_search_leaves_an_initial_out_and_says_so():
    result = {'people': [
        {'name': 'Ada Lovelace, PhD', 'company_domain': 'acme.com'},
        {'name': 'Henry W.', 'company_domain': 'acme.com'},
    ]}
    [find] = next_steps(_run('people.search', {}, result))
    assert find['inputs'] == [{'first_name': 'Ada', 'last_name': 'Lovelace', 'company_domain': 'acme.com'}]
    assert find['note'].endswith('1 left out: their name gives no full last name to look up.')


def test_rows_with_a_domain_but_no_usable_name_do_not_ask_for_the_domain():
    assert next_steps(_run('people.search', {}, {'people': [{'name': 'Henry W.', 'company_domain': 'acme.com',
                                                             'current_company': 'Acme'}]})) == []


def test_person_enrich_reads_the_name_the_same_way():
    steps = next_steps(_run('person.enrich', {'linkedin_url': 'x'},
                            {'person': {'name': 'Hunter Moore, PhD, PE'}, 'company': {'domain': 'acme.com'}}))
    assert steps[0]['input'] == {'first_name': 'Hunter', 'last_name': 'Moore', 'company_domain': 'acme.com'}


def test_rows_without_a_domain_ask_for_the_domain_first():
    steps = next_steps(_run('people.search', {}, {'people': [{'name': 'Ada Lovelace', 'current_company': 'Acme'}]}))
    assert steps[0]['capability'] == 'company.search' and steps[0]['input']['query'] == 'Acme'


def test_a_masked_preview_points_at_the_reveal_not_at_contact_find():
    rows = [{'person_id': 'p1', 'name': 'Ada Lo***e', 'first_name': 'Ada', 'last_name_masked': 'Lo***e',
             'current_company': 'Acme', 'company_domain': 'acme.com', 'email': ''},
            {'person_id': 'p2', 'name': 'Bo Ch***n', 'first_name': 'Bo', 'current_company': 'Acme', 'email': ''}]
    [step] = next_steps(_run('people.search', {'company_domains': ['acme.com'], 'detail': 'short'},
                             {'people': rows, 'preview': True}))
    assert step['capability'] == 'people.search' and step['input'] == {'person_ids': ['p1', 'p2']}
    assert 'charged' in step['note']


def test_company_enrich_carries_the_domain_forward():
    steps = next_steps(_run('company.enrich', {'domain': 'acme.com'}, {'company': {'domain': 'acme.com'}}))
    assert [s['capability'] for s in steps] == ['people.search', 'company.jobs', 'company.technologies']
    assert steps[0]['input']['company_domains'] == ['acme.com']


def test_jobs_suggest_a_watch_on_the_same_input():
    steps = next_steps(_run('company.jobs', {'domain': 'acme.com'}, {'jobs': [{'url': 'u'}]}))
    assert steps[0]['call'] == 'watch' and steps[0]['input'] == {'domain': 'acme.com'}


def test_posts_point_at_the_most_discussed_one():
    steps = next_steps(_run('social.search', {}, {'posts': [{'url': 'a', 'comments': 2}, {'url': 'b', 'comments': 9},
                                                         {'url': 'c', 'comments': 'n/a'}]}))
    assert steps[0]['input']['url'] == 'b'


def test_no_steps_for_raw_endpoints_failures_or_odd_shapes():
    assert next_steps(_run('contact.find', {}, {'email': 'a@b.c'}, endpoint='/x')) == []
    assert next_steps(_run('contact.find', {}, None, status='failed')) == []
    assert next_steps(_run('people.search', {}, {'people': 'not a list'})) == []
    assert next_steps(_run('seo.serp', {}, {'results': []})) == []


def test_batch_merges_the_same_follow_up_into_one_batch_run():
    per_item = [next_steps(_run('contact.find', {}, {'email': e, 'status': 'risky'})) for e in ('a@x.com', 'b@x.com')]
    per_item.append(next_steps(_run('contact.find', {}, {'email': 'a@x.com', 'status': 'risky'})))
    merged = merge_steps(per_item)
    assert len(merged) == 1
    assert merged[0]['call'] == 'batch_run' and merged[0]['capability'] == 'contact.verify'
    assert merged[0]['inputs'] == [{'email': 'a@x.com'}, {'email': 'b@x.com'}]




def test_run_receipt_carries_next_steps(signed_up):
    s = signed_up
    body = s['client'].post('/v1/run', headers=s['headers'], json={
        'capability': 'contact.find',
        'input': {'first_name': 'Ada', 'last_name': 'Lovelace', 'company_domain': 'acme.com'},
    }).json()
    assert body['status'] == 'succeeded'
    assert body['next_steps'][0]['capability'] == 'person.enrich'
    assert body['next_steps'][0]['input'] == {'email': body['result']['email']}
    listed = s['client'].get('/v1/runs', headers=s['headers']).json()['items']
    assert all('next_steps' not in r for r in listed)
