"""Least-privilege run policy for the standalone Chorus OAuth client."""
from decimal import Decimal, InvalidOperation

PLATFORMS = {'tiktok','instagram','youtube','x'}


def validate_chorus_run(body):
    try:
        cap = Decimal(body.routing.max_cost or 'NaN')
        if not cap.is_finite() or cap <= 0 or not isinstance(body.input,dict):
            return False
        if body.endpoint or body.provider or cap>Decimal('.15'):
            return False
        if body.capability=='web.scrape':
            return True
        limit=body.input.get('limit',10)
        return (body.capability in ('social.search','social.profile','social.posts','social.post') and
                body.input.get('platform') in PLATFORMS and isinstance(limit,int) and not isinstance(limit,bool) and 1<=limit<=20)
    except (InvalidOperation,TypeError,ValueError):
        return False
