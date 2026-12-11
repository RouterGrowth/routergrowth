"""Public Hacker News search, routed and metered by RouterGrowth."""
import html
import re
import time
import httpx
from ..errors import err
from ..pricing import FLOOR_MICRO
from .base import Outcome, Quote, RawProviderResponse

ENDPOINTS={'social.search':['search_by_date']}
PLATFORMS={'social.search':['hackernews']}
PRICING={'social.search':{'base':FLOOR_MICRO,'per_result':0}}
VERIFIED={'social.search'}


def plain(value):
    return html.unescape(re.sub(r'<[^>]*>', ' ', str(value or ''))).strip()


class HackerNewsAdapter:
    provider_slug='hnsearch'
    platform='hackernews'
    def __init__(self,price_micro=FLOOR_MICRO):
        self.price_micro=price_micro
    def supported_capabilities(self):
        return ['social.search']
    def validate_input(self,capability,payload):
        if capability!='social.search' or payload.get('platform')!=self.platform:
            raise err('provider_not_available','Unsupported search platform for this provider.')
        query=payload.get('query')
        limit=payload.get('limit',15)
        if not isinstance(query,str) or not 1<=len(query.strip())<=250:
            raise err('invalid_request','query must contain 1–250 characters.')
        if isinstance(limit,bool) or not isinstance(limit,int) or not 1<=limit<=50:
            raise err('invalid_request','limit must be an integer from 1 to 50.')
        return {**payload,'query':query.strip(),'limit':limit}
    def quote(self,capability,payload):
        return Quote(FLOOR_MICRO)
    def execute(self,capability,payload,credential):
        started=time.monotonic()
        try:
            r=httpx.get('https://hn.algolia.com/api/v1/search_by_date',params={
                'query':payload['query'],'tags':'(story,comment)','hitsPerPage':payload['limit'],
                'numericFilters':f'created_at_i>{int(time.time())-30*86400}',
                'typoTolerance':'false','removeWordsIfNoResults':'none'},timeout=25)
            body=r.json()
            data={'posts':[{'id':str(p.get('objectID','')),'url':'https://news.ycombinator.com/item?id='+str(p.get('objectID','')),
                'text':plain(p.get('comment_text') or '\n'.join(filter(None,[p.get('title'),p.get('story_text')]))),
                'created_at':p.get('created_at'),'author':p.get('author'),'author_handle':p.get('author'),
                'community':'Hacker News','parent_title':plain(p.get('story_title')),
                'parent_url':'https://news.ycombinator.com/item?id='+str(p['story_id']) if p.get('story_id') else '',
                'engagement':{'points':p.get('points'),'replies':p.get('num_comments')}} for p in body.get('hits',[])[:payload['limit']]]} if r.status_code==200 and isinstance(body.get('hits'),list) else {'error':'Search unavailable'}
            return RawProviderResponse(r.status_code if 'posts' in data else max(r.status_code,502),data,int((time.monotonic()-started)*1000))
        except (httpx.HTTPError,ValueError,TypeError):
            return RawProviderResponse(502,{'error':'Search unavailable'},int((time.monotonic()-started)*1000))
    def classify(self,capability,response):
        if response.status_code>=400:
            return Outcome('provider_error',False,'Public search unavailable')
        return Outcome('succeeded',True) if response.payload.get('posts') else Outcome('no_match',False)
    def normalize(self,capability,response):
        return response.payload
    def cost(self,capability,payload,response):
        return 0,'measured'
